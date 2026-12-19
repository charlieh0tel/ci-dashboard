#!/usr/bin/env python3
"""Build a static CI dashboard for one owner's repositories.

Everything is resolved here, at build time, and written into index.html. The
page makes no API calls of its own: a browser fetching the GitHub API would be
capped at 60 requests an hour per visitor, and a page that needs a token is a
page that leaks one.

Reads GITHUB_TOKEN (the Actions token is enough -- every repository listed is
public). Writes index.html and status.json next to itself, or into --out-dir.
"""

import argparse
import base64
import collections
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"

# Repositories outside the owner's account that belong on the board anyway.
EXTRA_REPOS = ["PAARA-org/w6otx"]

# Forks and archives are noise: nobody is watching CI on a fork of direwolf.
# What is left still includes long-dormant repositories, so a repository only
# earns a row if it has CI or an open pull request -- see `interesting()`.


# Requests made, by which allowance they draw on. The Actions token gets a
# repository 1,000 REST requests an hour and, separately, 1,000 GraphQL
# points, shared by every workflow in it. collect prints the tally so that a
# change which doubles it shows up in the log before it shows up as a board
# full of "could not check".
SPENT = collections.Counter()


def spent_on(url):
    parts = urllib.parse.urlsplit(url)
    if parts.hostname != urllib.parse.urlsplit(API).hostname:
        return "elsewhere"
    return "graphql" if parts.path == "/graphql" else "rest"


class CouldNotCheck(Exception):
    """A question that got no answer, as opposed to the answer "nothing".

    The message is the reason as the page will print it.
    """


def refusal(e):
    """Why an HTTP error means "could not check", in a few words."""
    if e.code in (403, 429):
        # The primary limit says so in a header, the secondary one with
        # Retry-After or only in the body.
        limited = (
            e.code == 429
            or e.headers.get("x-ratelimit-remaining") == "0"
            or e.headers.get("retry-after")
            or b"rate limit" in e.read().lower()
        )
        if limited:
            return "rate limited"
    if e.code >= 500:
        return f"server error (HTTP {e.code})"
    return f"refused (HTTP {e.code})"


def fetch(req, what, timeout=30):
    """The body of a response, or None if the thing asked for does not exist.

    Those are the only two answers. A rate limit, a refusal, a server error
    and a dead network all raise CouldNotCheck instead: this used to return
    None for a 403 exactly as for a 404, so a build that ran out of API
    allowance published a board with rows and details missing and nothing on
    it to say so.
    """
    # A hundred and fifty requests per build, unattended, four times an hour: a
    # single timeout should not cost a repository its row.
    for attempt in range(3):
        SPENT[spent_on(req.full_url)] += 1
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                print(f"  {what}: HTTP 404, skipping", file=sys.stderr)
                return None
            if e.code in (403, 429, 451):
                # Waiting a few seconds does not lift a rate limit or a block.
                raise CouldNotCheck(refusal(e)) from e
            if e.code < 500:
                # A bad token or a malformed request is this build's own
                # fault, and every other request will fail the same way.
                raise
            why = refusal(e)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            why = "network error"
            print(f"  {what}: {e}", file=sys.stderr)
        if attempt < 2:
            print(f"  {what}: {why}, retrying", file=sys.stderr)
            time.sleep(2 * (attempt + 1))
    raise CouldNotCheck(why)


def api(path, token, params=None):
    url = f"{API}{path}"
    if params:
        url += "?" + "&".join(f"{k}={v}" for k, v in params.items())
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "ci-dashboard",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    body = fetch(req, path)
    return None if body is None else json.loads(body)


def graphql(query, token):
    """One GraphQL query's data. A repository that does not exist is null."""
    req = urllib.request.Request(
        f"{API}/graphql",
        data=json.dumps({"query": query}).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "ci-dashboard",
        },
        method="POST",
    )
    reply = json.loads(fetch(req, "graphql", timeout=60) or b"{}")
    # GraphQL reports most failures in the body of a 200. NOT_FOUND is the
    # 404 of this API and leaves the field null; anything else means part of
    # the answer is missing, and there is no telling an empty list from one
    # that was never filled in.
    for error in reply.get("errors") or []:
        kind, message = error.get("type"), error.get("message", "")
        if kind == "NOT_FOUND":
            print(f"  graphql: {message}, skipping", file=sys.stderr)
            continue
        print(f"  graphql: {kind}: {message}", file=sys.stderr)
        if kind == "RATE_LIMITED" or "rate limit" in message.lower():
            raise CouldNotCheck("rate limited")
        raise CouldNotCheck(f"GraphQL error ({kind or 'unspecified'})")
    if not reply.get("data"):
        raise CouldNotCheck("GraphQL error (no data)")
    return reply["data"]


# Which lockfiles to read, and the OSV ecosystem each one's contents belong to.
# uv.lock earns its place: GitHub does not list uv as a supported ecosystem, so
# Dependabot will not open a fix PR for those projects, and this is the only
# place their advisories show up outside their own CI.
LOCKFILES = (
    ("Cargo.lock", "crates.io"),
    ("uv.lock", "PyPI"),
    ("package-lock.json", "npm"),
)


# What is read from each repository's tree: the lockfiles at the default
# branch and again at the newest release, the manifests at the branch only.
LOCKS = tuple(name for name, _ in LOCKFILES)
MANIFESTS = ("Cargo.toml", "package.json")
BLOB = "... on Blob { text isTruncated }"

# Everything the board needs from one repository that GraphQL can supply, in
# one query for several repositories at a time. Asked for one REST call at a
# time this was about ten requests per repository -- the repository, its pull
# requests, each pull request's checks, five files, the release, three more
# files at the release, the tags and a commit per tag -- and over 500 of the
# 720 a full crawl made. Workflow runs are not in GraphQL and stay REST.
#
# The rollup's contexts are the check runs the pull request page shows. Asking
# for check suites and their runs instead would be the same answer at about
# ten times the cost in rate limit points, which are charged for what a query
# could return rather than what it does.
SNAPSHOT = """
fragment snapshot on Repository {
  url
  pushedAt
  defaultBranchRef { name }
  pullRequests(states: OPEN, first: 50,
               orderBy: {field: CREATED_AT, direction: DESC}) {
    nodes {
      number title url isDraft updatedAt
      author { __typename login }
      commits(last: 1) { nodes { commit { statusCheckRollup {
        contexts(first: 100) {
          nodes { __typename ... on CheckRun { status conclusion } }
        }
      } } } }
    }
  }
  latestRelease { tagName tagCommit { __AT_RELEASE__ } }
  refs(refPrefix: "refs/tags/", first: 1,
       orderBy: {field: TAG_COMMIT_DATE, direction: DESC}) { nodes { name } }
  __AT_HEAD__
}
""".replace(
    "__AT_HEAD__",
    " ".join(
        f'f{i}: object(expression: "HEAD:{name}") {{ {BLOB} }}'
        for i, name in enumerate(LOCKS + MANIFESTS)
    ),
).replace(
    "__AT_RELEASE__",
    " ".join(
        f'f{i}: file(path: "{name}") {{ object {{ {BLOB} }} }}'
        for i, name in enumerate(LOCKS)
    ),
)

# Repositories per query. A lockfile is tens to hundreds of kilobytes and a
# query that runs too long is cut off, so not all sixty at once.
SNAPSHOT_BATCH = 10


def snapshots(names, token):
    """{full_name: what SNAPSHOT says about it, or None if there is no such}."""
    fields = []
    for i, full_name in enumerate(names):
        owner, name = full_name.split("/", 1)
        fields.append(
            f"r{i}: repository(owner: {json.dumps(owner)}, "
            f"name: {json.dumps(name)}) {{ ...snapshot }}"
        )
    query = f"query {{ rateLimit {{ cost }} {' '.join(fields)} }} {SNAPSHOT}"
    data = graphql(query, token)
    SPENT["points"] += data["rateLimit"]["cost"]
    out = {}
    for i, full_name in enumerate(names):
        node = data.get(f"r{i}")
        if node:
            release = node["latestRelease"] or {}
            node["files"] = {
                name: node.pop(f"f{j}") for j, name in enumerate(LOCKS + MANIFESTS)
            }
            node["release_files"] = {
                name: (entry or {}).get("object")
                for j, name in enumerate(LOCKS)
                for entry in [(release.get("tagCommit") or {}).get(f"f{j}")]
            }
        out[full_name] = node
    return out


def repos_for(owner, token):
    out, page = [], 1
    while True:
        batch = api(
            f"/users/{owner}/repos",
            token,
            {"per_page": 100, "page": page, "type": "owner"},
        )
        if not batch:
            break
        out.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return [r for r in out if not r["fork"] and not r["archived"] and not r["private"]]


def latest_runs(full_name, branch, token):
    """The most recent run of each workflow, wherever it ran.

    Filtering to the default branch hid whole workflows: nec2-js releases by
    pushing <package>@<version> tags, so its Release workflow never runs on
    main and the only chip it ever showed was a stray workflow_dispatch from
    August that failed. Tag runs count, and the chip says which ref it was.

    Newest means created, not updated: re-running an old run bumps its
    updated_at. ee_stuff showed a red Pages build because an older commit's
    failed run was re-run after main's fix had already gone green.
    """
    anywhere, total = _runs(full_name, token, {})
    if total <= RUNS_PAGE:
        # Every run the repository has is already in hand, so the branch's
        # are among them and asking again would only repeat the answer. That
        # is the case for every repository without CI, which is a third of
        # the account.
        runs_on_branch = [r for r in anywhere if r["head_branch"] == branch]
    else:
        runs_on_branch, _ = _runs(full_name, token, {"branch": branch})
    newest = {r["workflow_id"]: r for r in reversed(runs_on_branch)}
    for run in anywhere:
        current = newest.get(run["workflow_id"])
        if not current or run["created_at"] > current["created_at"]:
            newest[run["workflow_id"]] = run

    runs = []
    for run in newest.values():
        runs.append(
            {
                "name": run["name"],
                "conclusion": run["conclusion"],
                "url": run["html_url"],
                "finished": run["updated_at"],
                "event": run["event"],
                # Named only when it is not the default branch, so a release
                # chip says which tag produced it.
                "ref": None if run["head_branch"] == branch else run["head_branch"],
            }
        )
    return sorted(runs, key=lambda r: r["name"].lower())


RUNS_PAGE = 50


def _runs(full_name, token, extra):
    """Completed runs, newest first, minus the ones that are not this repo's CI.

    And how many runs the query matched in all, before that filter and beyond
    the one page asked for.
    """
    params = {"per_page": RUNS_PAGE, "exclude_pull_requests": "true", **extra}
    data = api(f"/repos/{full_name}/actions/runs", token, params) or {}
    runs = [
        run
        for run in data.get("workflow_runs", [])
        # Dependabot's own update jobs arrive as `dynamic` runs, one per
        # dependency examined, and fail routinely on advisories it cannot fix.
        # A skipped run is one whose every job was skipped: it ran nothing and
        # says nothing. dependabot-automerge is skipped on every pull request
        # that is not Dependabot's, and showed a grey chip on every row; the
        # run before it, where the workflow did something, is the one to show.
        if run.get("event") != "dynamic"
        and run["status"] == "completed"
        and run["conclusion"] != "skipped"
    ]
    return runs, data.get("total_count", 0)


def open_prs(node):
    prs = []
    for pr in node["pullRequests"]["nodes"]:
        # A deleted account has no author; REST calls it ghost. And REST
        # spells a bot's login with the suffix, which is what status.json has
        # always carried.
        author = pr["author"] or {"login": "ghost"}
        bot = "[bot]" if author.get("__typename") == "Bot" else ""
        head = pr["commits"]["nodes"]
        rollup = (head[0]["commit"]["statusCheckRollup"] if head else None) or {}
        prs.append(
            {
                "number": pr["number"],
                "title": pr["title"],
                "url": pr["url"],
                "draft": pr["isDraft"],
                "author": author["login"] + bot,
                "updated": pr["updatedAt"],
                "checks": pr_checks((rollup.get("contexts") or {}).get("nodes", [])),
            }
        )
    return prs


def pr_checks(contexts):
    """Roll a pull request's check runs up to one word."""
    # Commit statuses share the list; only check runs have ever counted here.
    runs = [c for c in contexts if c["__typename"] == "CheckRun"]
    if not runs:
        return "none"
    if any(r["status"] != "COMPLETED" for r in runs):
        return "running"
    bad = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED"}
    if any(r["conclusion"] in bad for r in runs):
        return "failing"
    return "passing"


OSV_API = "https://api.osv.dev/v1"
# OSV carries the RustSec database, so the advisories here are the ones
# `cargo audit` would report -- without needing a Rust toolchain in this build.
OSV_BATCH = 500


def post_json(url, payload):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "ci-dashboard"},
        method="POST",
    )
    body = fetch(req, url, timeout=60)
    return None if body is None else json.loads(body)


def lockfile(full_name, ref, token, name="Cargo.lock"):
    """One lockfile at one ref, or None if the repository has no such file."""
    data = api(f"/repos/{full_name}/contents/{name}", token, {"ref": ref})
    if not data:
        return None
    if data.get("content"):
        return base64.b64decode(data["content"]).decode("utf-8", "replace")
    # Over a megabyte: the contents API stops inlining and hands back a URL.
    url = data.get("download_url")
    if not url:
        return None
    body = fetch(urllib.request.Request(url), f"{full_name}/{name}")
    return None if body is None else body.decode("utf-8", "replace")


def blob_text(blob, full_name, ref, token, name):
    """A file's text from a snapshot, or None if the repository has no such.

    GraphQL cuts a large blob short and says so; the contents API is asked
    for the whole of those, and only those.
    """
    if not blob:
        return None
    if blob["isTruncated"] or blob["text"] is None:
        return lockfile(full_name, ref, token, name)
    return blob["text"]


def packages(lock_text, lock_name):
    """(name, version) for everything pinned in a lockfile.

    Cargo.lock and uv.lock are both TOML with the same [[package]] shape, so
    they parse the same way. package-lock.json is JSON, keyed by install path.
    """
    if not lock_text:
        return []
    if lock_name.endswith(".json"):
        try:
            data = json.loads(lock_text)
        except json.JSONDecodeError:
            return []
        out = []
        for path, spec in (data.get("packages") or {}).items():
            # "" is the project itself; the rest are node_modules/<name>, which
            # nests for transitive copies -- the last segment is the package.
            if not path or not isinstance(spec, dict) or "version" not in spec:
                continue
            out.append((path.split("node_modules/")[-1], spec["version"]))
        return out
    out = []
    for block in lock_text.split("[[package]]")[1:]:
        name = re.search(r'^name = "([^"]+)"', block, re.MULTILINE)
        version = re.search(r'^version = "([^"]+)"', block, re.MULTILINE)
        if name and version:
            out.append((name.group(1), version.group(1)))
    return out


def osv_lookup(pkgs, cache):
    """Advisory ids per (ecosystem, name, version), asking OSV only what is new."""
    unknown = sorted({p for p in pkgs if p not in cache})
    for i in range(0, len(unknown), OSV_BATCH):
        chunk = unknown[i : i + OSV_BATCH]
        body = {
            "queries": [
                {"package": {"name": n, "ecosystem": eco}, "version": v}
                for eco, n, v in chunk
            ]
        }
        results = (post_json(f"{OSV_API}/querybatch", body) or {}).get("results", [])
        for pkg, result in zip(chunk, results):
            cache[pkg] = [v["id"] for v in (result or {}).get("vulns", [])]
    found = {}
    for pkg in pkgs:
        for vid in cache.get(pkg, []):
            found.setdefault(vid, set()).add(f"{pkg[1]} {pkg[2]}")
    return found


def osv_detail(vid, cache):
    if vid not in cache:
        data = api_get_json(f"{OSV_API}/vulns/{vid}") or {}
        summary = data.get("summary") or data.get("details", "")
        # RustSec's "unmaintained" and "unsound" advisories live per-affected
        # package, not at the top level. cargo audit prints these as warnings
        # rather than vulnerabilities, and so does this.
        informational = any(
            (a.get("database_specific") or {}).get("informational")
            for a in data.get("affected", [])
        )
        cache[vid] = {
            "id": vid,
            "summary": summary.strip().split("\n")[0][:110],
            "informational": informational,
            "aliases": data.get("aliases") or [],
        }
    return cache[vid]


def dedupe(items):
    """One entry per finding.

    OSV returns the RustSec advisory and its GHSA/CVE twin as separate hits for
    the same problem, which triples the count for anything in rustls. Group by
    alias and keep the RUSTSEC id, so the page says what cargo audit would.
    """
    kept, index = [], {}
    for a in sorted(items, key=lambda a: (not a["id"].startswith("RUSTSEC"), a["id"])):
        ids = {a["id"], *a["aliases"]}
        hit = next((index[i] for i in ids if i in index), None)
        if hit:
            hit["crates"] = sorted(set(hit["crates"]) | set(a["crates"]))
            continue
        kept.append(a)
        for i in ids:
            index[i] = a
    return kept


def api_get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "ci-dashboard"})
    body = fetch(req, url)
    return None if body is None else json.loads(body)


def advisories(node, full_name, token, pkg_cache, vuln_cache):
    """Advisories on the default branch and in the newest release, compared.

    They answer different questions: the branch says whether the problem is
    fixed, the release says whether what people can install still has it.
    """
    out = {"main": [], "published": [], "tag": None, "has_lock": False, "locks": []}

    def pinned(ref, files):
        """Everything pinned at a ref, across every lockfile the repo has."""
        found = []
        for name, ecosystem in LOCKFILES:
            text = blob_text(files[name], full_name, ref, token, name)
            if text is None:
                continue
            if name not in out["locks"]:
                out["locks"].append(name)
            found += [(ecosystem, n, v) for n, v in packages(text, name)]
        return found

    on_branch = pinned(node["defaultBranchRef"]["name"], node["files"])
    if not on_branch:
        return out
    out["has_lock"] = True
    for vid, pkgs in osv_lookup(on_branch, pkg_cache).items():
        out["main"].append({**osv_detail(vid, vuln_cache), "crates": sorted(pkgs)})

    release = node["latestRelease"]
    if release:
        out["tag"] = release["tagName"]
        at_release = pinned(release["tagName"], node["release_files"])
        for vid, pkgs in osv_lookup(at_release, pkg_cache).items():
            out["published"].append(
                {**osv_detail(vid, vuln_cache), "crates": sorted(pkgs)}
            )
    for key in ("main", "published"):
        out[key] = dedupe(out[key])
        out[key].sort(key=lambda a: (a["informational"], a["id"]))
    return out


REGISTRIES = {
    "crates.io": "https://crates.io/api/v1/crates/{name}",
    "npm": "https://registry.npmjs.org/{name}/latest",
}


def manifests(node, full_name, token):
    """(registry, package, version) for everything this repo could publish.

    Read from the manifests rather than guessed from the repository name: the
    two are often different, and a name collision on a public registry belongs
    to whoever registered it first.
    """
    out = []
    ref, files = node["defaultBranchRef"]["name"], node["files"]
    cargo = blob_text(files["Cargo.toml"], full_name, ref, token, "Cargo.toml")
    if cargo and "[package]" in cargo:
        head = cargo.split("[package]", 1)[1].split("\n[", 1)[0]
        name = re.search(r'^name = "([^"]+)"', head, re.MULTILINE)
        version = re.search(r'^version = "([^"]+)"', head, re.MULTILINE)
        # publish = false says this crate is not for a registry. Cargo refuses
        # to publish it, and a board reporting "not published" for it would be
        # reporting an intention nobody has.
        wanted = not re.search(r"^publish = false", head, re.MULTILINE)
        if name and version and wanted:
            out.append(("crates.io", name.group(1), version.group(1)))

    root = blob_text(files["package.json"], full_name, ref, token, "package.json")
    if root:
        try:
            spec = json.loads(root)
        except json.JSONDecodeError:
            spec = {}
        if spec.get("workspaces"):
            # A workspace root is not itself published; its members are.
            listing = api(f"/repos/{full_name}/contents/packages", token, {"ref": ref})
            for entry in listing or []:
                member = lockfile(
                    full_name, ref, token, f"packages/{entry['name']}/package.json"
                )
                try:
                    m = json.loads(member or "{}")
                except json.JSONDecodeError:
                    continue
                if m.get("name") and m.get("version") and not m.get("private"):
                    out.append(("npm", m["name"], m["version"]))
        elif spec.get("name") and spec.get("version") and not spec.get("private"):
            out.append(("npm", spec["name"], spec["version"]))
    return out


def registry_version(registry, package, full_name, cache):
    """What the registry serves, but only if it agrees this repo owns it.

    crates.io has a `weather` crate belonging to somebody else entirely.
    Matching on name alone would report a stranger's releases as yours, so the
    registry's own repository field has to point back here.
    """
    key = (registry, package)
    if key in cache:
        return cache[key]
    data = api_get_json(REGISTRIES[registry].format(name=package))
    version = repo_url = None
    if data and registry == "crates.io" and data.get("crate"):
        version = data["crate"].get("max_version")
        repo_url = data["crate"].get("repository") or ""
    elif data and registry == "npm":
        version = data.get("version")
        repo_url = ((data.get("repository") or {}) or {}).get("url") or ""
    if version and full_name.lower() not in (repo_url or "").lower():
        version = None  # same name, different project
    cache[key] = version
    return version


APT_PACKAGES = (
    "https://charlieh0tel.github.io/apt-repo/dists/bookworm/main/binary-amd64/Packages"
)
APT_MAP = "/repos/charlieh0tel/apt-repo/contents/packages.tsv"


def apt_repository(token):
    """What the APT repository actually serves, by source repository.

    Two fetches, once per build: apt-repo's packages.tsv says which repository
    a package comes from, and the published Packages index says which version
    is installable today. A repository can ship several packages -- renogymon
    ships four -- so the tsv name is matched as a prefix.
    """
    index = api_get_text(APT_PACKAGES)
    if not index:
        return {}
    serving, name = {}, None
    for line in index.splitlines():
        if line.startswith("Package: "):
            name = line.split(": ", 1)[1].strip()
        elif line.startswith("Version: ") and name:
            serving[name] = line.split(": ", 1)[1].strip()
            name = None

    data = api(APT_MAP, token)
    if not data or not data.get("content"):
        return {}
    out = {}
    for row in base64.b64decode(data["content"]).decode().splitlines():
        if row.startswith("#") or not row.strip():
            continue
        parts = row.split("\t")
        if len(parts) < 2:
            continue
        repo, pkg = parts[0].strip(), parts[1].strip()
        found = {
            n: v for n, v in serving.items() if n == pkg or n.startswith(pkg + "-")
        }
        if found:
            out[repo] = found
    return out


def api_get_text(url):
    req = urllib.request.Request(url, headers={"User-Agent": "ci-dashboard"})
    body = fetch(req, url)
    return None if body is None else body.decode("utf-8", "replace")


def newest_tag(node, release_tag):
    """The tag a reader would call the latest one.

    The release tag when there is a release. Otherwise the newest tag by commit
    date: nec2-js publishes by pushing <package>@<version> tags and cuts no
    releases. The order is asked for, not assumed -- this used to take the
    first five tags REST listed, in whatever order that was, and look up each
    one's commit to find the newest of those.
    """
    if release_tag:
        return release_tag, "release"
    tags = node["refs"]["nodes"]
    return (tags[0]["name"] if tags else None), "tag"


def upstream(repo, node, full_name, token, reg_cache, apt_serving):
    """Where this repository's code has actually got to, per channel.

    The GitHub release is not the answer: usbrelay-rs had a v0.1.1 release for
    months while crates.io sat on 0.1.0. Each registry is asked directly.
    """
    rows = []
    tag, kind = newest_tag(node, repo["advisories"].get("tag"))
    if tag:
        rows.append(
            {
                "channel": "newest " + kind,
                "package": tag,
                "published": "",
                "source": None,
                "behind": False,
            }
        )
    for registry, package, version in manifests(node, full_name, token):
        live = registry_version(registry, package, full_name, reg_cache)
        rows.append(
            {
                "channel": registry,
                "package": package,
                # A package the manifest declares but the registry does not
                # serve is worth saying out loud, not omitting.
                "published": live or "not published",
                "source": version,
                "behind": bool(live) and live != version,
            }
        )
    for package, version in sorted(apt_serving.get(full_name, {}).items()):
        rows.append(
            {
                "channel": "apt",
                "package": package,
                "published": version,
                # The Debian revision and any CI suffix are not upstream versions.
                "source": None,
                "behind": False,
            }
        )
    return rows


def interesting(repo):
    return bool(repo["runs"] or repo["prs"])


def health(repo):
    """Red only for failures that still describe the current code.

    The newest run of a workflow can be months old -- a release triggered by
    hand, a workflow that only fires on tags -- and a failure from before the
    last push refers to code that is no longer there. Counting those paints a
    repository red forever over something already superseded, which is the
    fastest way to teach someone to ignore this page.
    """
    live = [r for r in repo["runs"] if not r["stale"]]
    if any(r["conclusion"] not in ("success", "skipped", "neutral") for r in live):
        return "failing"
    if live:
        return "passing"
    return "unknown"


def examine(full_name, node, token, caches, apt_serving):
    """Everything the board says about one repository, or None for no row."""
    pkg_cache, vuln_cache, reg_cache = caches
    # No default branch means no commits, so nothing to run CI on or review.
    if not node or not node["defaultBranchRef"]:
        return None
    branch = node["defaultBranchRef"]["name"]
    repo = {
        "name": full_name,
        "url": node["url"],
        "unchecked": None,
        "branch": branch,
        "pushed": node["pushedAt"],
        "runs": latest_runs(full_name, branch, token),
        "prs": open_prs(node),
        "advisories": advisories(node, full_name, token, pkg_cache, vuln_cache),
    }
    for run in repo["runs"]:
        # Only default-branch runs go stale. A tag run describes the tag,
        # and stays true however far main moves afterwards -- marking a
        # successful release stale because someone merged a README fix
        # since would be telling people to distrust a result that is fine.
        run["stale"] = not run["ref"] and run["finished"] < node["pushedAt"]
    repo["published"] = upstream(repo, node, full_name, token, reg_cache, apt_serving)
    repo["health"] = health(repo)
    return repo if interesting(repo) else None


def unread(full_name, why):
    """The row for a repository with a question nobody answered.

    One unanswered question spoils the row: half a row would show "no
    advisories" or "no pull requests" for the half not asked. It gets a row
    regardless of `interesting()`, because whether it is interesting is one
    of the things nobody could find out.
    """
    print(f"  {full_name}: could not check: {why}", file=sys.stderr)
    return {
        "name": full_name,
        "url": f"https://github.com/{full_name}",
        "unchecked": str(why),
        "health": "unknown",
    }


def collect(owner, token, only=None):
    """The rows, and whatever could not be read that is not one repository's."""
    out, unchecked = [], []
    # Shared across repositories: the same crate at the same version resolves
    # to the same answer, and these repos overlap heavily.
    caches = {}, {}, {}
    try:
        apt_serving = apt_repository(token)
    except CouldNotCheck as e:
        apt_serving = {}
        unchecked.append({"what": "APT repository", "why": str(e)})
    # A pull request check names a few repositories and leaves the listing
    # alone: the Actions token's allowance is shared with the build that
    # deploys, and a check has no use for the other fifty-odd.
    names = only or EXTRA_REPOS
    if not only:
        try:
            names = [r["full_name"] for r in repos_for(owner, token)] + EXTRA_REPOS
        except CouldNotCheck as e:
            unchecked.append({"what": "repository list", "why": str(e)})
    names = sorted(set(names))
    for start in range(0, len(names), SNAPSHOT_BATCH):
        batch = names[start : start + SNAPSHOT_BATCH]
        try:
            nodes = snapshots(batch, token)
        except CouldNotCheck as e:
            # One query answers for the whole batch, so all of it is unread.
            out.extend(unread(full_name, e) for full_name in batch)
            continue
        for full_name in batch:
            print(f"- {full_name}", file=sys.stderr)
            try:
                repo = examine(full_name, nodes[full_name], token, caches, apt_serving)
            except CouldNotCheck as e:
                repo = unread(full_name, e)
            if repo:
                out.append(repo)
    return sorted(out, key=rank), unchecked


def short(name):
    return name.split("/", 1)[1] if "/" in name else name


def group(repo):
    """Which section a repository belongs in, and why it is there.

    A release people can install with a known advisory in it outranks a red
    build: the build is a problem for you, the release is a problem for them.
    """
    if repo["unchecked"]:
        # Ahead of everything: these are the rows the page knows least about.
        return -1
    if real(repo["advisories"]["published"]) or repo["health"] == "failing":
        return 0
    if repo["prs"]:
        return 1
    return 2


def rank(repo):
    if repo["unchecked"]:
        return (group(repo), short(repo["name"]).lower())
    # Count, not presence. Seven advisories outranks one, which the previous
    # key got backwards by asking only whether there were any.
    published = len(real(repo["advisories"]["published"]))
    on_main = len(real(repo["advisories"]["main"]))
    return (
        group(repo),
        -published,
        0 if repo["health"] == "failing" else 1,
        -on_main,
        -len(repo["prs"]),
        # The displayed name. Sorting on owner/name puts the one repository
        # from another organisation at the end, looking misfiled.
        short(repo["name"]).lower(),
    )


def real(items):
    """Advisories proper, dropping the unmaintained/yanked notices."""
    return [a for a in items if not a["informational"]]


def ago(stamp, now):
    when = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    secs = (now - when).total_seconds()
    for limit, div, unit in (
        (3600, 60, "min"),
        (86400, 3600, "hour"),
        (None, 86400, "day"),
    ):
        if limit is None or secs < limit:
            n = max(1, int(secs // div))
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return stamp


CSS = """
:root {
  color-scheme: light dark;
  --bg: #fbfbfa; --card: #ffffff; --line: #e4e2dd; --ink: #1d1c1a;
  --muted: #6b6862; --pass: #2f7d4f; --fail: #c0392b; --warn: #a06a00;
  --accent: #3b5bdb;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #17181a; --card: #1f2023; --line: #303236; --ink: #e9e8e6;
    --muted: #9a9892; --pass: #5bbd7f; --fail: #ef7a6d; --warn: #d9a441;
    --accent: #8ea3f0;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 32px 16px 64px; background: var(--bg); color: var(--ink);
  font: 15px/1.5 ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
}
.wrap { max-width: 960px; margin: 0 auto; }
.top { display: flex; align-items: center; gap: 16px; margin-bottom: 4px; }
h1 { font-size: 22px; margin: 0; letter-spacing: -0.01em; }
.rebuild { margin-left: auto; font-size: 13px; text-decoration: none;
  color: var(--accent); border: 1px solid var(--line); border-radius: 6px;
  padding: 5px 11px; white-space: nowrap; }
.rebuild:hover { border-color: var(--accent); }
.sub { color: var(--muted); font-size: 13px; margin: 0 0 24px; }
.summary { display: flex; gap: 20px; flex-wrap: wrap; margin: 0 0 24px;
  padding: 14px 16px; background: var(--card); border: 1px solid var(--line);
  border-radius: 10px; }
.summary div { font-size: 13px; color: var(--muted); }
.summary b { display: block; font-size: 22px; color: var(--ink); font-weight: 600; }
.summary b.fail { color: var(--fail); }
h2.section { font-size: 12px; text-transform: uppercase; letter-spacing: 0.06em;
  color: var(--muted); font-weight: 600; margin: 26px 0 8px; }
h2.section:first-of-type { margin-top: 0; }
h2.section .count { font-weight: 400; text-transform: none; letter-spacing: 0; }
.repo { background: var(--card); border: 1px solid var(--line); border-radius: 10px;
  padding: 14px 16px; margin-bottom: 10px; }
.repo.failing { border-left: 3px solid var(--fail); }
.repo.unchecked { border-left: 3px solid var(--warn); }
.warn { margin: 0 0 24px; padding: 12px 16px; background: var(--card);
  border: 1px solid var(--warn); border-left-width: 3px; border-radius: 10px;
  font-size: 13px; }
.warn p { margin: 0; }
.warn p + p { margin-top: 6px; }
.warn b { color: var(--warn); }
.repo header { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
.repo h2 { font-size: 15px; margin: 0; font-weight: 600; }
.repo h2 a { color: var(--ink); text-decoration: none; }
.repo h2 a:hover { color: var(--accent); }
.when { color: var(--muted); font-size: 12px; margin-left: auto; }
.chips { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 10px; }
.chip { font-size: 12px; padding: 2px 9px; border-radius: 999px; text-decoration: none;
  border: 1px solid var(--line); color: var(--muted); white-space: nowrap; }
.chip.success { color: var(--pass); border-color: color-mix(in srgb, var(--pass) 35%, transparent); }
.chip.failure { color: var(--fail); border-color: color-mix(in srgb, var(--fail) 45%, transparent);
  font-weight: 600; }
.chip.other { color: var(--warn); border-color: color-mix(in srgb, var(--warn) 40%, transparent); }
.prs { margin: 10px 0 0; padding: 10px 0 0; border-top: 1px dashed var(--line);
  list-style: none; }
.prs li { display: flex; gap: 8px; align-items: baseline; padding: 3px 0; font-size: 13px; }
.prs a { color: var(--accent); text-decoration: none; }
.prs a:hover { text-decoration: underline; }
.num { color: var(--muted); font-variant-numeric: tabular-nums; }
.state { font-size: 11px; padding: 1px 7px; border-radius: 999px; border: 1px solid var(--line);
  color: var(--muted); margin-left: auto; white-space: nowrap; }
.state.passing { color: var(--pass); }
.state.failing { color: var(--fail); font-weight: 600; }
.state.running { color: var(--warn); }
.draft { font-size: 11px; color: var(--muted); border: 1px solid var(--line);
  border-radius: 4px; padding: 0 5px; }
.pub { margin-top: 10px; padding-top: 10px; border-top: 1px dashed var(--line);
  font-size: 13px; }
.pub-line { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; }
.chan { color: var(--muted); font-size: 12px; min-width: 76px; }
.pkg { color: var(--ink); }
.ver { font-variant-numeric: tabular-nums; color: var(--muted); }
.behind { color: var(--warn); font-size: 12px; }
.same { color: var(--pass); font-size: 12px; }
.adv { margin-top: 10px; padding-top: 10px; border-top: 1px dashed var(--line);
  font-size: 13px; }
.adv-line { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; }
.adv-label { color: var(--muted); font-size: 12px; min-width: 76px; }
.adv-clean { color: var(--pass); }
.adv-count { color: var(--fail); font-weight: 600; }
.adv-info { color: var(--warn); }
.adv-list { margin: 6px 0 0; padding-left: 0; list-style: none; color: var(--muted);
  font-size: 12px; }
.adv-list li { padding: 1px 0; }
.adv-list a { color: var(--fail); text-decoration: none; }
.adv-list a:hover { text-decoration: underline; }
.adv-list .crate { color: var(--ink); }
.stale, .why { margin-top: 6px; font-size: 12px; color: var(--warn); }
.chip.stale-chip { opacity: 0.45; font-weight: 400; }
#age.old { color: var(--warn); font-weight: 600; }
footer { color: var(--muted); font-size: 12px; margin-top: 28px; text-align: center; }
footer a { color: var(--muted); }
@media (max-width: 600px) {
  .when { margin-left: 0; width: 100%; }
  .state { margin-left: 0; }
  .prs li { flex-wrap: wrap; }
}
"""


# Reload only when the data behind the page has actually changed, and say how
# old it is meanwhile. The build runs every 15 minutes and Pages caches for ten
# minutes, so polling faster than this buys nothing; and a board that quietly
# stops updating -- a delayed cron, or GitHub disabling the schedule after 60
# days of no activity -- should say so rather than look equally authoritative
# at one minute old and at three days.
REFRESH_JS = """<script>
(function () {
  var built = new Date("__GENERATED__");
  var el = document.getElementById("age");
  function human(ms) {
    var m = Math.round(ms / 60000);
    if (m < 1) return "just now";
    if (m < 60) return m + " min ago";
    var h = Math.round(m / 60);
    if (h < 24) return h + (h === 1 ? " hour ago" : " hours ago");
    var d = Math.round(h / 24);
    return d + (d === 1 ? " day ago" : " days ago");
  }
  function tick() {
    if (!el) return;
    var age = Date.now() - built.getTime();
    el.textContent = "updated " + human(age);
    // Two builds missed at a 15-minute cadence: suspect the schedule.
    el.className = age > 40 * 60000 ? "old" : "";
  }
  tick();
  setInterval(tick, 30000);
  setInterval(function () {
    fetch("status.json?t=" + Date.now(), { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (d && d.generated && d.generated !== "__GENERATED__") location.reload();
      })
      .catch(function () { /* offline or a bad deploy: keep showing the age */ });
  }, 120000);
})();
</script>"""


def published_html(repo, e):
    """What each registry serves, and whether the branch has moved past it."""
    rows = repo.get("published") or []
    if not rows:
        return []
    parts = ["<div class='pub'>"]
    for row in rows:
        if row["behind"]:
            note = f" <span class='behind'>source is {e(row['source'])}</span>"
        elif row["source"] and row["published"] not in ("", "not published"):
            note = " <span class='same'>= source</span>"
        elif row["source"]:
            # Declared by the manifest, absent from the registry: saying it
            # matches the source would be nonsense.
            note = f" <span class='behind'>source is {e(row['source'])}</span>"
        else:
            note = ""
        behind = note
        parts.append(
            f"<div class='pub-line'><span class='chan'>{e(row['channel'])}</span>"
            f"<span class='pkg'>{e(row['package'])}</span>"
            f"<span class='ver'>{e(row['published'])}</span>{behind}</div>"
        )
    parts.append("</div>")
    return parts


def advisory_line(label, items, tag=None):
    vulns, info = real(items), [a for a in items if a["informational"]]
    suffix = f" ({tag})" if tag else ""
    if vulns:
        body = f"<span class='adv-count'>{len(vulns)} advisories</span>"
    else:
        body = "<span class='adv-clean'>clean</span>"
    if info:
        body += f" <span class='adv-info'>+{len(info)} unmaintained/yanked</span>"
    return f"<div class='adv-line'><span class='adv-label'>{label}{suffix}</span>{body}</div>"


def advisory_html(repo, e):
    adv = repo["advisories"]
    if not adv["has_lock"]:
        return []
    parts = ["<div class='adv'>"]
    parts.append(advisory_line("on main", adv["main"]))
    # Only when there is a release to compare against. Five repositories here
    # never cut one -- the uv projects do not release, nec2-js ships by tag --
    # so the row said the same non-fact about them on every build. What they
    # publish is in the block above.
    if adv["tag"]:
        parts.append(advisory_line("at release", adv["published"], e(adv["tag"])))
    # The gap is the actionable part: fixed on the branch, still out there in
    # the last release, and only a new tag closes it.
    fixed = {a["id"] for a in real(adv["main"])}
    out_there = real(adv["published"])
    if out_there and not [a for a in out_there if a["id"] in fixed]:
        parts.append(
            "<div class='stale'>Fixed on main but not in the newest GitHub "
            "release — cutting a tag ships the fix.</div>"
        )
    shown = real(adv["published"]) or real(adv["main"])
    if shown:
        parts.append("<ul class='adv-list'>")
        for a in shown[:6]:
            url = f"https://osv.dev/vulnerability/{a['id']}"
            crates = ", ".join(a["crates"][:3])
            parts.append(
                f"<li><a href='{e(url)}'>{e(a['id'])}</a> "
                f"<span class='crate'>{e(crates)}</span> — {e(a['summary'])}</li>"
            )
        parts.append("</ul>")
    parts.append("</div>")
    return parts


# Inlined as a data URI so the page stays one file, and red only when a build
# is failing, so a pinned tab says whether CI needs attention. Releases with
# advisories deliberately do not turn it red. Amber when nothing is known to
# be failing but something could not be checked: green would be claiming more
# than the build found out. The colours sit between the
# light and dark palettes because a tab strip follows the browser theme, not
# the page's. "#" would end a data URI, hence %23.
FAVICON = (
    "<link rel='icon' href=\"data:image/svg+xml,"
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'>"
    "<circle cx='8' cy='8' r='7' fill='%23{}'/></svg>\">"
)


# What the reader loses when something that is not a repository goes unread.
MISSING = {
    "APT repository": "APT versions are missing from every row",
    "repository list": "repositories are missing from this page",
}


def warning_html(repos, unchecked, e):
    """Say what this build could not find out, before anything it did."""
    lines = []
    blind = [r for r in repos if r["unchecked"]]
    if blind:
        reasons = [r["unchecked"] for r in blind]
        counts = ", ".join(
            f"{e(why)} ({reasons.count(why)})" for why in sorted(set(reasons))
        )
        lines.append(
            f"{len(blind)} of {len(repos)} repositories could not be checked: "
            f"{counts}. Those rows are marked; they are not passing, failing "
            "or quiet."
        )
    lines.extend(
        f"The {e(u['what'])} could not be read ({e(u['why'])}), so "
        f"{MISSING.get(u['what'], 'what it supplies is missing')}."
        for u in unchecked
    )
    if not lines:
        return []
    lines[0] = f"<b>Incomplete.</b> {lines[0]}"
    return [
        "<div class='warn' role='alert'>",
        *(f"<p>{line}</p>" for line in lines),
        "</div>",
    ]


def render(repos, owner, now, unchecked=()):
    e = html.escape
    checked = [r for r in repos if not r["unchecked"]]
    blind = len(repos) != len(checked) or unchecked
    failing = [r for r in checked if r["health"] == "failing"]
    prs = [(r, p) for r in checked for p in r["prs"]]
    shipping = [r for r in checked if real(r["advisories"]["published"])]
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{e(owner)}'s CI Status</title>",
        FAVICON.format("d8574a" if failing else "c08a1e" if blind else "3f9a62"),
        f"<style>{CSS}</style></head><body><div class='wrap'>",
        (
            f"<div class='top'><h1>{e(owner)}'s CI Status</h1>"
            # Links rather than fires: triggering a workflow needs a token with
            # actions:write, and this page is public, so the only way to make
            # the button real is to put a credential in the browser.
            "<a class='rebuild' target='_blank' rel='noopener' "
            "href='https://github.com/"
            f"{e(owner)}/ci-dashboard/actions/workflows/build.yml'>Rebuild now "
            "&rarr;</a></div>"
        ),
        (
            f"<p class='sub'>Vulnerable releases and red builds first, then "
            f"anything awaiting review. Latest run of each workflow, wherever it "
            f"ran, and open pull requests across {len(repos)} active repositories. "
            f"Rebuilt {e(now.strftime('%Y-%m-%d %H:%M UTC'))} "
            "(<span id='age'></span>).</p>"
        ),
        *warning_html(repos, unchecked, e),
        "<div class='summary'>",
        f"<div><b class='{'fail' if failing else ''}'>{len(failing)}</b>repos failing</div>",
        f"<div><b>{len(prs)}</b>open pull requests</div>",
        (
            f"<div><b class='{'fail' if shipping else ''}'>{len(shipping)}</b>"
            "releases with advisories</div>"
        ),
        f"<div><b>{len(repos)}</b>repos watched</div>",
        "</div>",
    ]
    titles = {
        -1: "Could not check",
        0: "Needs attention",
        1: "Open pull requests",
        2: "Quiet",
    }
    seen_groups = set()
    for r in repos:
        g = group(r)
        if g not in seen_groups:
            seen_groups.add(g)
            n = sum(1 for x in repos if group(x) == g)
            parts.append(
                f"<h2 class='section'>{e(titles[g])} "
                f"<span class='count'>({n})</span></h2>"
            )
        short = (
            r["name"].split("/", 1)[1]
            if r["name"].startswith(owner + "/")
            else r["name"]
        )
        if r["unchecked"]:
            # No chips, no pull requests, no "pushed": an empty version of any
            # of those would be a claim, and none of it was read.
            parts.append(
                "<section class='repo unchecked'>"
                f"<header><h2><a href='{e(r['url'])}'>{e(short)}</a></h2></header>"
                f"<div class='why'>Could not check: {e(r['unchecked'])}</div>"
                "</section>"
            )
            continue
        parts.append(
            f"<section class='repo {r['health']}'>"
            f"<header><h2><a href='{e(r['url'])}'>{e(short)}</a></h2>"
            f"<span class='when'>pushed {e(ago(r['pushed'], now))}</span></header>"
        )
        if r["runs"]:
            parts.append("<div class='chips'>")
            for run in r["runs"]:
                cls = (
                    "success"
                    if run["conclusion"] == "success"
                    else "failure"
                    if run["conclusion"] == "failure"
                    else "other"
                )
                if run["stale"]:
                    cls += " stale-chip"
                title = (
                    f" title='Ran {ago(run['finished'], now)}, before the last push'"
                    if run["stale"]
                    else ""
                )
                ref = f" @{e(run['ref'])}" if run.get("ref") else ""
                parts.append(
                    f"<a class='chip {cls}' href='{e(run['url'])}'{title}>"
                    f"{e(run['name'])} · {e(run['conclusion'] or 'n/a')}{ref}"
                    f"{' (stale)' if run['stale'] else ''}</a>"
                )
            parts.append("</div>")
        if r["prs"]:
            parts.append("<ul class='prs'>")
            for p in r["prs"]:
                draft = "<span class='draft'>draft</span>" if p["draft"] else ""
                parts.append(
                    f"<li><span class='num'>#{p['number']}</span>"
                    f"<a href='{e(p['url'])}'>{e(p['title'])}</a>{draft}"
                    f"<span class='state {p['checks']}'>{e(p['checks'])}</span></li>"
                )
            parts.append("</ul>")
        parts.extend(published_html(r, e))
        parts.extend(advisory_html(r, e))
        parts.append("</section>")
    footer = (
        "<footer>Built by <a href='https://github.com/"
        f"{e(owner)}/ci-dashboard'>ci-dashboard</a>. "
        "Public, non-fork repositories with CI or an open pull request. "
        "Advisories from <a href='https://osv.dev'>OSV</a>, which carries RustSec "
        "and GitHub's database: a GHSA- id is one <code>cargo audit</code> does "
        "not see. Yanked versions are registry state rather than advisories, so "
        "they appear only in <code>cargo audit</code>.</footer>"
    )
    parts.extend(
        (
            footer,
            REFRESH_JS.replace("__GENERATED__", now.isoformat()),
            "</div></body></html>",
        )
    )
    return "\n".join(parts)


# status.json is the contract between the two halves, not a by-product of
# rendering. Bump this when its shape changes in a way a reader would notice.
SCHEMA = 2


def do_collect(owner, out_dir, only=None, max_requests=None):
    """Ask the world what is true, and write it down. Network, no HTML."""
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        sys.exit("GITHUB_TOKEN is required (the Actions token is enough)")
    now = dt.datetime.now(dt.timezone.utc)
    repos, unchecked = collect(owner, token, only)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "status.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "schema": SCHEMA,
                "generated": now.isoformat(),
                "owner": owner,
                "unchecked": unchecked,
                "repos": repos,
            },
            f,
            indent=2,
        )
    blind = sum(1 for r in repos if r["unchecked"])
    print(
        f"{len(repos)} repositories written to {path}, {blind} of them unchecked",
        file=sys.stderr,
    )
    github = SPENT["rest"] + SPENT["graphql"]
    print(
        f"{github} GitHub API requests: {SPENT['rest']} REST, {SPENT['graphql']} "
        f"GraphQL costing {SPENT['points']} points; {SPENT['elsewhere']} "
        "requests elsewhere",
        file=sys.stderr,
    )
    if max_requests is not None and github > max_requests:
        sys.exit(f"{github} GitHub API requests is over the {max_requests} allowed")
    return path


def do_render(status_path, out_dir):
    """Turn what was written down into a page. No network."""
    with open(status_path, encoding="utf-8") as f:
        data = json.load(f)
    if data.get("schema") != SCHEMA:
        sys.exit(
            f"{status_path} is schema {data.get('schema')}, this build.py reads {SCHEMA}"
        )
    now = dt.datetime.fromisoformat(data["generated"])
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "index.html")
    with open(path, "w", encoding="utf-8") as f:
        owner = data.get("owner", "charlieh0tel")
        f.write(render(data["repos"], owner, now, data["unchecked"]))
    print(f"{len(data['repos'])} repositories rendered to {path}", file=sys.stderr)


def main():
    # Declared once and attached to the top level and to each subcommand, so
    # `render --out-dir X` works as readily as `--out-dir X render`.
    # SUPPRESS rather than a real default: a subparser re-declaring an option
    # overwrites whatever the top level parsed, so `--out-dir X render` would
    # quietly write to the default directory instead of X.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--owner", default=argparse.SUPPRESS)
    common.add_argument("--out-dir", default=argparse.SUPPRESS)
    ap = argparse.ArgumentParser(
        parents=[common],
        description="Collect the fleet's status, and render it. With no "
        "subcommand it does both, which is what CI runs.",
    )
    sub = ap.add_subparsers(dest="command")
    collect_cmd = sub.add_parser(
        "collect", parents=[common], help="write status.json (network)"
    )
    collect_cmd.add_argument(
        "--repo",
        action="append",
        metavar="OWNER/NAME",
        help="collect only this repository instead of everything the owner "
        "has; repeat for more than one",
    )
    collect_cmd.add_argument(
        "--max-requests",
        type=int,
        metavar="N",
        help="fail, after writing status.json, if it took more than N "
        "requests to the GitHub API",
    )
    render_cmd = sub.add_parser(
        "render", parents=[common], help="write index.html from status.json"
    )
    render_cmd.add_argument("status", nargs="?")
    args = ap.parse_args()
    owner = getattr(args, "owner", "charlieh0tel")
    out_dir = getattr(args, "out_dir", os.path.dirname(os.path.abspath(__file__)))

    if args.command == "collect":
        do_collect(owner, out_dir, args.repo, args.max_requests)
    elif args.command == "render":
        do_render(args.status or os.path.join(out_dir, "status.json"), out_dir)
    else:
        do_render(do_collect(owner, out_dir), out_dir)


if __name__ == "__main__":
    main()
