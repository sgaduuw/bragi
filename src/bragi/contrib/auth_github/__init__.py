"""GitHub OAuth plugin for bragi.

Builds an Authlib OAuth2 client against GitHub's authorize / token
/ user endpoints, registers it as an OAuthProviderSpec, and ships
three routes:

- `/auth/github/login`: starts signing in.
- `/auth/github/link`: starts linking a GitHub account to the
  current user.
- `/auth/github/callback`: consumes the code, fetches the
  profile, and signs in the user who linked that GitHub account
  or links it to the current user. It never creates a user.

GitHub does OAuth2 + a `/user` API call rather than full OIDC,
but Authlib abstracts the difference; a later swap to Authentik
or Keycloak (real OIDC providers) reuses the same shape.
"""
