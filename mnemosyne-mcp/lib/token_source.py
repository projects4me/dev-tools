"""The bearer token for Mnemosyne: the caller's own Gaia token, from gaia-mcp's client. With GAIA_TOKEN_FILE set it is
read from that file on every request (Talos renews the delegated token while the run goes on); otherwise the client
signs in with GAIA_* (client credentials or password) and caches the token until shortly before it expires.
Never log a token."""

from . import gaia_client


class TokenError(Exception):
    """No token: the token file is unreadable or empty, or the Gaia sign-in failed."""


class TokenSource:
    def __init__(self, gaia=None):
        self.gaia_mcp = gaia_client.load()
        self.gaia = gaia if gaia is not None else self.gaia_mcp.Gaia()

    def token(self):
        try:
            return self.gaia.token()
        except self.gaia_mcp.GaiaError as e:
            raise TokenError(f"No Gaia token for Mnemosyne: {e}")

    def renew(self):
        """A new token after Mnemosyne refused the last one: the token file is read again, a signed-in token is
        dropped and replaced."""
        self.gaia.forget_token()
        return self.token()
