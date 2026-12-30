"""Redirect resolution middleware.

Installs a 404 errorhandler on the delivery app that calls
`pm.hook.resolve_redirect` before serving a real 404. On hit:
emits 301 / 302 / 307 / 308 (or 410 Gone if `status_code=410`).
On miss: passes through to a real 404 response.

Admin URLs are statically defined so admin does not install this
handler; only delivery does.

Chain resolution follows a chain to its end: if `/a → /b → /c → /d`,
the user gets one redirect from `/a` to `/d` instead of three
browser-visible round-trips. Following stops at the
first target that serves content: rules left by earlier edits may lead
on from an address that is live again. A direct or indirect
loop (`/a → /b → /a`) is detected via the `seen` set and served
as 500 with a log line so the operator notices. A loop of rules that
edits left behind is no mistake (a page was moved and moved back) and
means that nothing is there: a plain 404. A chain that goes on for
`MAX_REDIRECT_HOPS` hops counts as a loop too: a rule such as
`/blog/ → /blog/blog/` applies to its own result, so no address ever
comes back. Sending the browser on from there would never end.

The first hop's status code propagates to the user-visible
response: a 301 chain stays 301 regardless of any intermediate
302s. A 410 (Gone) at any point in the chain short-circuits to
410, because the destination is gone and following further is
meaningless.

External absolute URLs (`https://other.example/...`) terminate
chain-follow at that hop: the resolver only knows about the
current site, and following off-site would race against external
state.

The handler reads `g.site` (populated by `site_resolver`). If
no site is resolved, it short-circuits to a real 404 without
calling the hook (there's nothing to look up against).
"""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from flask import Flask, current_app, g, redirect, request
from werkzeug.exceptions import HTTPException
from werkzeug.wrappers import Response

from bragi.core.errors import render_error
from bragi.core.models.redirect import RedirectSource

# Far more than a page is renamed in practice, so a chain that gets here
# has no end.
MAX_REDIRECT_HOPS = 20
# A regex rule can double the address with every hop.
MAX_ADDED_LENGTH = 2048


def _live_address(target: str) -> str | None:
    """Where a site-local redirect target leads by itself, without rules.

    Returns the target if it serves content, the address its view redirects
    to (the home page's own address, `?page=N`), or None if nothing is there.
    Runs the view, so the dispatcher stays the only judge of what exists.
    """
    try:
        adapter = current_app.create_url_adapter(request)
        assert adapter is not None
        endpoint, args = adapter.match(unquote(urlsplit(target).path), method="GET")
        view = current_app.ensure_sync(current_app.view_functions[endpoint])
        response = current_app.make_response(view(**args))
    except HTTPException:
        return None
    except Exception:
        # Its own address is where a failing page should be reported.
        current_app.logger.exception("Redirect target %r failed to render", target)
        return target
    response.close()
    return (response.location or target) if response.status_code < 400 else None


def _no_end(chain: list[str], circle: list[str]) -> Response:
    """The answer for a chain that leads nowhere; `circle` are its rules' sources."""
    if RedirectSource.FROM_EDITS.issuperset(circle):
        return render_error(404)
    current_app.logger.warning("Redirect loop detected on %.200r (chain: %.500s)", chain[0], chain)
    return render_error(500)


def register_redirect_handler(app: Flask) -> None:
    """Install the 404-fallback redirect handler on `app`."""

    @app.errorhandler(404)
    def _handle_404(_exc: object) -> Response:
        site = g.get("site")
        if site is None:
            return render_error(404)

        pm = current_app.extensions["plugin_manager"]
        initial_path = request.path
        current_path = initial_path
        seen = [initial_path]
        sources: list[str] = []
        first_status: int | None = None
        final_target: str | None = None
        tail = ""  # the last `?query#fragment` of a target; rules match paths

        for _ in range(MAX_REDIRECT_HOPS):
            result = pm.hook.resolve_redirect(site=site, path=current_path)
            if result is None and final_target and final_target not in seen:
                # Slug-change rules on imported content hold encoded sources.
                result = pm.hook.resolve_redirect(site=site, path=final_target)
            if result is None:
                break
            # Checked only once another rule applies, since it costs a render.
            if final_target is not None and (live := _live_address(final_target)):
                final_target = live
                break
            if first_status is None:
                first_status = result.status_code
            # 410 anywhere in the chain is terminal: the destination
            # is gone, so the chain dead-ends.
            if result.status_code == 410:
                return render_error(410)
            final_target = result.target
            sources.append(result.source)
            # External absolute URLs end the chain: we can't (and
            # shouldn't try to) resolve them through our own
            # redirect table.
            if not final_target.startswith("/"):
                tail = ""
                break
            target = final_target
            final_target = re.split("[?#]", target, maxsplit=1)[0]
            tail = target[len(final_target) :] or tail
            # Targets are URLs; the next lookup needs a path, as in a request.
            current_path = unquote(final_target)
            # Direct or indirect loop: a target already in the chain
            # means another step would revisit it. The rules before it only
            # lead in and may be fine.
            if current_path in seen:
                return _no_end([*seen, final_target], sources[seen.index(current_path) :])
            seen.append(current_path)
            if len(current_path) > len(initial_path) + MAX_ADDED_LENGTH:
                return _no_end(seen, sources[-1:])
        else:
            # Where the circle starts is unknown, but by now it is in it.
            return _no_end(seen, sources[MAX_REDIRECT_HOPS // 2 :])

        if final_target is None:
            return render_error(404)
        # `first_status` is set whenever `final_target` is, by the
        # loop body's "first non-None hop" path.
        assert first_status is not None
        return redirect(final_target + tail, code=first_status)
