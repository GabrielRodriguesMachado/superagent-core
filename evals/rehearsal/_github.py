import re
from email.utils import parsedate_to_datetime
from time import monotonic, sleep, time

import httpx

POLL_SECONDS = 5


class Failure(Exception):
    pass


def rate_delay(response, now):
    headers = response.headers
    delays = []
    if retry := headers.get('retry-after'):
        try:
            delays.append(float(retry))
        except ValueError:
            delays.append(parsedate_to_datetime(retry).timestamp() - now)
    if headers.get('x-ratelimit-remaining') == '0':
        delays.append(float(headers.get('x-ratelimit-reset', now + 60)) - now)
    if not delays and response.status_code == 403 and 'secondary rate limit' in response.text.casefold():
        return 60
    return max(0, *delays) if delays else None


class GitHub:
    def __init__(self, client, repository, timeout, *, clock=monotonic, pause=sleep, wall=time):
        self.client = client
        self.root = f'https://api.github.com/repos/{repository}'
        self.clock, self.pause, self.wall = clock, pause, wall
        self.deadline = clock() + timeout
        self.next_request = clock()

    def remaining(self):
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise Failure('Prazo do ensaio esgotado.')
        return remaining

    def wait(self, seconds):
        self.pause(min(seconds, self.remaining()))

    def request(self, method, path, body=None):
        url = self.root + path if isinstance(path, str) else path
        while True:
            if (delay := self.next_request - self.clock()) > 0:
                self.wait(delay)
            try:
                response = self.client.request(method, url, json=body, timeout=min(30, self.remaining()))
            except httpx.HTTPError:
                raise Failure('Falha de comunicação com o GitHub.') from None
            delay = rate_delay(response, self.wall())
            if delay is not None or response.status_code == 429:
                self.next_request = self.clock() + max(POLL_SECONDS, delay if delay is not None else 60)
                if method == 'GET' and response.status_code in (403, 429):
                    continue
            if response.status_code not in (200, 201):
                raise Failure(f'GitHub recusou {method} com HTTP {response.status_code}.')
            return response

    def get(self, path):
        return self.request('GET', path).json()

    def pages(self, path, *, key=None, **params):
        endpoint = httpx.URL(self.root + path)
        url = endpoint.copy_merge_params({'per_page': 100, **params})
        while True:
            response = self.request('GET', url)
            items = response.json()
            yield from ((items.get(key) if key else items) or [])
            next_link = response.links.get('next', {}).get('url')
            if not next_link:
                return
            url = httpx.URL(next_link)
            if re.fullmatch(r'/repositories/[0-9]+' + re.escape(path), url.path):
                url = url.copy_with(path=endpoint.path)
            if url.copy_with(query=None) != endpoint:
                raise Failure('Paginação fora do endpoint esperado.')
