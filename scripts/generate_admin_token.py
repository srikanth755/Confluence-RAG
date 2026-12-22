"""Generate an admin bearer token and the hash to configure.

Usage: python scripts/generate_admin_token.py
Prints the token once (give it to the administrator) and ADMIN_TOKEN_HASH (put it in .env or Secrets Manager).
Only the hash is ever stored by the app.
"""
import hashlib
import secrets

#
token = 'rag_' + secrets.token_urlsafe(32)
print('Admin token (keep it secret, shown only now):')
print(f'  {token}')
print('\nSet this in .env / Secrets Manager:')
print(f'  ADMIN_TOKEN_HASH={hashlib.sha256(token.encode()).hexdigest()}')
