"""Documentation links must work inside the site without a database or GitHub."""

from html.parser import HTMLParser
import re
from urllib.parse import unquote, urljoin, urlsplit

from fastapi.testclient import TestClient
import pytest
from starlette.requests import Request

from ecc_challenges.app import TEMPLATES
from ecc_challenges.catalog import CHALLENGES
from ecc_challenges.pages import DOCUMENTS
from scripts.build_site_docs import OUTPUT, build_bundle, render_document
from test_catalog import application
from test_results import UnavailableDB


class Links(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.hrefs = []
        self.ids = set()
        self.tags = set()
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        attrs = dict(attrs)
        if tag == "a" and "href" in attrs:
            self.hrefs.append(attrs["href"])
        if "id" in attrs:
            self.ids.add(attrs["id"])


@pytest.mark.parametrize("name", sorted(TEMPLATES.env.list_templates()))
def test_every_template_compiles(name):
    """Name the broken template, rather than every page that renders it.

    A template that does not parse fails whichever test renders a page using
    it, and those failures name the page and the view, not the mistake. This
    compiles each template on its own, with the filters the application
    registers, so the failure names the file and the line.
    """
    TEMPLATES.env.get_template(name)


def test_documentation_bundle_matches_its_sources():
    assert OUTPUT.read_text() == build_bundle(), "Run python scripts/build_site_docs.py"
    assert not re.search(r"\b[0-9]{12}\b", OUTPUT.read_text())


@pytest.mark.parametrize("slug", sorted(DOCUMENTS))
def test_each_document_renders_without_a_database(slug):
    with TestClient(application(db=UnavailableDB()), base_url="https://ecc-challenges.com") as client:
        response = client.get(f"/docs/{slug}")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"].startswith("private,")
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert '<article class="document">' in response.text
    assert DOCUMENTS[slug]["html"] in response.text
    assert "h1" in Links(response.text).tags


@pytest.mark.parametrize("path,status", [
    ("/", 200), ("/status", 200), ("/pollard-rho", 200), ("/docs", 200), ("/install", 200),
    ("/docs/contributing", 200), ("/help", 200), ("/challenges/eccp-131", 200),
    ("/results/ecc2k-95", 200), ("/dashboard", 401), ("/missing-page", 404),
] + [(f"/docs/{slug}", 200) for slug in sorted(DOCUMENTS)]
  + [(f"/challenges/{challenge.id}", 200) for challenge in CHALLENGES])
def test_tag_manager_is_rendered_with_a_matching_csp_nonce(path, status):
    with TestClient(application(), base_url="https://ecc-challenges.com") as client:
        response = client.get(path)
    assert response.status_code == status
    # Every response, pages and errors alike, carries the same hardening headers.
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["strict-transport-security"].startswith("max-age=31536000")
    assert response.headers["permissions-policy"].startswith("camera=(), microphone=(), geolocation=()")
    assert response.headers["cross-origin-opener-policy"] == "same-origin"
    assert response.headers["cross-origin-resource-policy"] == "same-origin"
    policy = response.headers["content-security-policy"]
    directives = dict(part.strip().split(" ", 1) for part in policy.split(";"))
    scripts = re.findall(r'<script nonce="([A-Za-z0-9_-]+)">(.*?)</script>', response.text, re.S)
    assert len(scripts) == 1
    nonce, bootstrap = scripts[0]
    assert len(nonce) >= 32 and f"'nonce-{nonce}'" in directives["script-src"].split()
    assert "'unsafe-inline'" not in directives["script-src"].split()
    assert "'unsafe-eval'" not in directives["script-src"].split()
    assert "GTM-KTWXXVPF" in bootstrap
    assert response.text.index("<!-- Google Tag Manager -->") < response.text.index("<title>")
    assert response.text.split("<body>", 1)[1].lstrip().startswith(
        '<!-- Google Tag Manager (noscript) -->\n  <noscript><iframe '
        'src="https://www.googletagmanager.com/ns.html?id=GTM-KTWXXVPF" referrerpolicy="no-referrer"\n'
        '  height="0" width="0" style="display:none;visibility:hidden">')
    for name in ("script-src", "img-src", "connect-src", "frame-src"):
        assert "https://www.googletagmanager.com" in directives[name].split()
    sources = {name: set(value.split()) for name, value in directives.items()}
    # A GA4 tag published in the container can send hits, including to regional endpoints.
    assert {"https://*.google-analytics.com"} <= sources["img-src"]
    assert {"https://*.google-analytics.com", "https://*.analytics.google.com"} <= sources["connect-src"]
    # Tag Manager preview mode loads its badge, styles and fonts from Google hosts.
    assert {"https://tagmanager.google.com"} <= sources["script-src"]
    assert {"https://fonts.gstatic.com"} <= sources["font-src"]
    assert directives["default-src"] == "'none'"
    assert "'unsafe-eval'" not in policy and "*;" not in policy
    assert directives["frame-ancestors"] == "'none'"


def test_tag_manager_nonce_is_fresh_for_each_response():
    with TestClient(application(), base_url="https://ecc-challenges.com") as client:
        first = client.get("/")
        second = client.get("/")
    nonces = [re.search(r'<script nonce="([A-Za-z0-9_-]+)">', response.text)[1]
              for response in (first, second)]
    assert nonces[0] != nonces[1]
    assert nonces[0] not in second.headers["content-security-policy"]


def test_challenge_details_link_to_adjacent_certicom_challenges():
    with TestClient(application(), base_url="https://ecc-challenges.com") as client:
        for index, challenge in enumerate(CHALLENGES):
            page = Links(client.get(f"/challenges/{challenge.id}").text)
            challenge_links = [href for href in page.hrefs if href.startswith("/challenges/")]
            expected = []
            if index > 0:
                expected.append(f"/challenges/{CHALLENGES[index - 1].id}")
            if index + 1 < len(CHALLENGES):
                expected.append(f"/challenges/{CHALLENGES[index + 1].id}")
            assert challenge_links == expected, challenge.id
            assert "/status#challenges" in page.hrefs


@pytest.mark.parametrize("challenge", [item for item in CHALLENGES if item.solved_in_2009])
def test_solved_results_link_back_to_challenge(challenge):
    with TestClient(application(), base_url="https://ecc-challenges.com") as client:
        response = client.get(f"/results/{challenge.id}")
    assert response.status_code == 200
    links = Links(response.text)
    assert links.hrefs.count(f"/challenges/{challenge.id}") == 2
    assert "/status#challenges" in links.hrefs


def test_all_site_documentation_links_and_fragments_resolve():
    paths = ["/", "/status", "/docs", "/help", "/pollard-rho", "/install"]
    paths += [f"/challenges/{challenge.id}" for challenge in CHALLENGES]
    paths += [f"/results/{challenge.id}" for challenge in CHALLENGES if challenge.solved_in_2009]
    paths += [f"/docs/{slug}" for slug in DOCUMENTS]
    with TestClient(application(), base_url="https://ecc-challenges.com") as client:
        pages = {path: Links(client.get(path).text) for path in paths}
        request = Request({"type": "http", "method": "GET", "path": "/dashboard", "query_string": b"",
                           "headers": [], "session": {"github_id": 1}, "scheme": "https",
                           "server": ("ecc-challenges.com", 443)})
        pages["/dashboard"] = Links(TEMPLATES.get_template("dashboard.html").render(
            request=request, login="me", keys=[], csrf="x", issued=None, challenges=CHALLENGES,
            worker_image="example.invalid/image@sha256:" + "a" * 64,
            cpu_worker_image="example.invalid/cpu@sha256:" + "b" * 64,
            activity=None, multicurve_enabled=False, campaign_status=None,
            names={challenge.id: challenge.public()["name"] for challenge in CHALLENGES},
            selected_campaign="ecc2k-130", client_os="linux"))
        for source, page in pages.items():
            for href in page.hrefs:
                link = urlsplit(urljoin("https://ecc-challenges.com" + source, href))
                host = link.hostname or ""
                assert host != "github.com" and not host.endswith(".github.com"), (source, href)
                assert host != "raw.githubusercontent.com", (source, href)
                if host != "ecc-challenges.com" or link.path in {"/auth/github", "/dashboard"}:
                    continue
                if link.path not in pages:
                    response = client.get(link.path)
                    assert response.status_code == 200, (source, href, response.status_code)
                    pages_for_target = Links(response.text)
                else:
                    pages_for_target = pages[link.path]
                if link.fragment:
                    assert unquote(link.fragment) in pages_for_target.ids, (source, href)


def test_install_page_and_its_aliases():
    with TestClient(application(db=UnavailableDB()), base_url="https://ecc-challenges.com") as client:
        page = client.get("/install", headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)"})
        assert page.status_code == 200
        assert 'id="os-macos" checked' in page.text
        assert "https://ecc-challenges.com/install.sh | sh" in page.text
        assert "https://ecc-challenges.com/install.ps1 | iex" in page.text
        assert "docker run" in page.text
        for alias in ("/download", "/setup", "/get-started"):
            response = client.get(alias, follow_redirects=False)
            assert response.status_code == 308 and response.headers["location"] == "/install", alias
        for script in ("/install.sh", "/install.ps1"):
            assert client.get(script).status_code == 200


@pytest.mark.parametrize("path", ["/docs/unknown", "/docs/operations.md", "/docs/%2e%2e/pyproject.toml",
                                  "/docs/%2Fetc%2Fpasswd", "/docs/problems/missing"])
def test_document_routes_are_allowlisted(path):
    with TestClient(application(), base_url="https://ecc-challenges.com") as client:
        response = client.get(path)
    assert response.status_code == 404
    assert "Page not found" in response.text


def test_document_renderer_escapes_html_and_preserves_readable_content():
    document = render_document("docs/example.md", '''# Example

<script>alert("unsafe")</script>

[Worker](running-a-worker.md#macos)
[GitHub](https://github.com/isogeny-labs/ecc-challenges)
[GitHub issue](https://github.com/isogeny-labs/ecc-challenges/issues/123)
[Old owner](https://github.com/aburan28/ecc-challenges/blob/main/docs/agents.md)
[Unsafe](javascript:alert(1))

```sh
echo '<img src=x onerror=alert(1)>'
```

## Repeat
## Repeat
''')
    html = document["html"]
    parsed = Links(html)
    assert "script" not in parsed.tags and "img" not in parsed.tags
    assert '/docs/running-a-worker#macos' in parsed.hrefs
    assert '/docs/project' in parsed.hrefs
    assert '/docs/agents' in parsed.hrefs
    assert all(not href.startswith(("javascript:", "https://github.com/")) for href in parsed.hrefs)
    assert "GitHub issue" in html
    assert {"repeat", "repeat-1"} <= parsed.ids


def test_progress_is_a_valid_accessible_number():
    from decimal import Decimal

    class ProgressValues(HTMLParser):
        def __init__(self, html):
            super().__init__()
            self.values = []
            self.feed(html)

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if attrs.get("role") == "progressbar":
                self.values.append(attrs)

    with TestClient(application(), base_url="https://ecc-challenges.com") as client:
        values = ProgressValues(client.get("/status").text).values
    # One combined bar per racing campaign: no public-only split to mislabel.
    assert len(values) == 1
    bar = values[0]
    assert re.fullmatch(r"\d+(\.\d+)?", bar["aria-valuenow"])
    assert Decimal(bar["aria-valuenow"]) > 0
    assert bar["aria-valuetext"].endswith("% of expected work")


@pytest.mark.parametrize("path", ["/", "/status"])
def test_missing_live_figures_do_not_imply_availability(path):
    with TestClient(application(db=UnavailableDB()), base_url="https://ecc-challenges.com") as client:
        response = client.get(path)
    assert response.status_code == 200
    html = response.text
    assert "Not open yet" not in html
    assert html.count("Status unavailable") == 14
    assert 'aria-labelledby="catalogue-title"' in html
    assert 'id="catalogue-title"' in html
    if path == "/":
        assert "Live figures are unavailable" in html
        assert "<dt>Open challenges</dt>" not in html
    else:
        assert "<dt>Open challenges</dt><dd>—" in html
        assert "Live count unavailable" in html
        assert "Update time unavailable." in html
        assert "unavailable UTC" not in html


def test_home_dates_the_displayed_snapshot():
    with TestClient(application(), base_url="https://ecc-challenges.com") as client:
        html = client.get("/").text
    assert re.search(r'Project figures as of <time datetime="[^"]+">[\d :-]+ UTC</time>', html)
    assert "Live count unavailable" not in html


@pytest.mark.parametrize("name", sorted(
    n for n in TEMPLATES.env.list_templates() if n.endswith(".html")))
def test_shell_copy_blocks_never_start_a_line_with_a_comment(name):
    """A pasted '#' line breaks the block in zsh, which is the macOS default.

    zsh leaves `interactivecomments` off, so a comment pasted into an
    interactive shell is executed rather than ignored. Reproduced on zsh 5.9:
    '# once: developer tools and a current Python' gives
    "zsh: command not found: #", and a comment containing parentheses, such as
    '# once: build tools (Debian/Ubuntu shown; ...)', is worse still —
    "zsh: parse error near ')'". bash ignores both, which is why this only ever
    showed up for people on a Mac.

    Explanatory notes belong in the prose above the block, where they cannot be
    copied. PowerShell blocks are exempt: '#' is a comment there, interactively
    too.
    """
    source = TEMPLATES.env.loader.get_source(TEMPLATES.env, name)[0]
    for block in re.findall(r"<pre[^>]*>(.*?)</pre>", source, re.S):
        text = re.sub(r"<[^>]+>", "", block)
        text = re.sub(r"\{%.*?%\}|\{\{.*?\}\}", "X", text, flags=re.S)
        lines = [line for line in text.split("\n") if line.strip()]
        powershell = any(line.lstrip().startswith(("irm ", "winget ", "$env:"))
                         for line in lines)
        if powershell:
            continue
        commented = [line for line in lines if line.lstrip().startswith("#")]
        assert not commented, (
            f"{name}: shell copy block starts a line with a comment, which "
            f"errors when pasted into interactive zsh: {commented[0]!r}")
