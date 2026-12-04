import httpx

from superagent.adapters._github import github_api_client


def test_github_api_client_sends_expected_headers():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200)

    with github_api_client("github-api-test-token", transport=httpx.MockTransport(respond)) as client:
        client.get("https://api.github.com/")

    (request,) = requests
    assert request.headers.get("Authorization") == "Bearer github-api-test-token"
    assert request.headers.get("Accept") == "application/vnd.github+json"
