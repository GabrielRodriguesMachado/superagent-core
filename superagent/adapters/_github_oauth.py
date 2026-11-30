import httpx


def fetch_oauth_login(client_id: str, client_secret: str, code: str) -> str | None:
    try:
        with httpx.Client(timeout=30) as client:
            response = client.post(
                'https://github.com/login/oauth/access_token',
                data={'client_id': client_id, 'client_secret': client_secret, 'code': code},
                headers={'Accept': 'application/json'},
            )
            response.raise_for_status()
            token = response.json()['access_token']
            if not isinstance(token, str) or not token:
                raise ValueError
            response = client.get('https://api.github.com/user', headers={'Authorization': 'Bearer ' + token})
            response.raise_for_status()
            login = response.json()['login']
            if not isinstance(login, str) or not login:
                raise ValueError
        return login
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return None
