#!/usr/bin/env python3
"""Fetch public source catalogs/playlists and publish three independent snapshots.

This updater treats upstream material as data only: no Spider/JAR/JS/Python plugin
is imported or executed. Each output is replaced only after it parses and passes
basic sanity checks, preserving the last known-good file on partial failures.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import hashlib
import ipaddress
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "output"
CONFIG = ROOT / "sources.json"
UA = "MinTV-SourceUpdater/1.0 (+https://github.com/snovate/mintv-source-updater)"
ADULT = re.compile(
    r"(成人|色情|情色|伦理片|番号|麻豆|天美|porn|xxx|adult|javdb|jable|hentai)",
    re.IGNORECASE,
)
PLUGIN = re.compile(r"\.(?:jar|apk|dex|js)(?:[?#;]|$)", re.IGNORECASE)


def log(kind: str, url: str, message: str) -> None:
    host = urllib.parse.urlsplit(url).hostname if url else ""
    line = f"[{kind}] {host or '-'} {message}"
    print(line.encode("utf-8", "backslashreplace").decode("utf-8"), flush=True)


def public_http_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname
        if parsed.scheme not in ("http", "https") or not host or parsed.username or parsed.password:
            return False
        normalized = host.rstrip(".").lower()
        if normalized == "localhost" or normalized.endswith((".local", ".lan", ".internal")):
            return False
        try:
            address = ipaddress.ip_address(normalized)
        except ValueError:
            return True
        return address.is_global
    except (ValueError, UnicodeError):
        return False


def request_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
    query = urllib.parse.quote(parts.query, safe="=&%:@!$'()*+,;/?-._~")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def validate_public_resolution(url: str) -> None:
    host = urllib.parse.urlsplit(url).hostname
    try:
        addresses = {row[4][0] for row in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
    except OSError as error:
        raise OSError("DNS lookup failed") from error
    if not addresses or any(not ipaddress.ip_address(address.split("%", 1)[0]).is_global
                            for address in addresses):
        raise ValueError("URL resolves to a non-public address")


class PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_http_url(newurl):
            raise urllib.error.HTTPError(newurl, code, "redirect to non-public URL", headers, fp)
        validate_public_resolution(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


HTTP = urllib.request.build_opener(PublicRedirectHandler())


def fetch(url: str, max_bytes: int, user_agent: str = "",
          timeout: int = 12) -> tuple[bytes, int]:
    if not public_http_url(url):
        raise ValueError("unsupported URL")
    validate_public_resolution(url)
    agent = user_agent if user_agent and len(user_agent) <= 512 else UA
    request = urllib.request.Request(request_url(url), headers={"User-Agent": agent, "Accept": "*/*"})
    started = time.monotonic()
    with HTTP.open(request, timeout=timeout) as response:
        if response.status < 200 or response.status >= 300:
            raise OSError(f"HTTP {response.status}")
        final_url = response.geturl()
        if not public_http_url(final_url):
            raise ValueError("redirected to a non-public URL")
        body = response.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise ValueError("feed exceeds size limit")
    return body, int((time.monotonic() - started) * 1000)


def read_json(body: bytes) -> dict:
    text = body.decode("utf-8-sig", errors="strict")
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value


def eligible_site(site: object) -> bool:
    if not isinstance(site, dict):
        return False
    try:
        site_type = int(site.get("type", -1))
    except (TypeError, ValueError):
        return False
    api = str(site.get("api", "")).strip()
    blob = json.dumps(site, ensure_ascii=False).lower()
    if site_type not in (0, 1) or not site.get("key") or not public_http_url(api):
        return False
    if site.get("jar") or PLUGIN.search(str(site.get("ext", ""))):
        return False
    if ADULT.search(blob) or any(x in blob for x in ("wexguard", "clbug.com", "扫码", "广告激活")):
        return False
    return True


def source_key(site: dict) -> str:
    return str(site.get("key", "")).strip()


def probe_site(site: dict) -> tuple[bool, int]:
    api = str(site.get("api", "")).strip()
    parts = urllib.parse.urlsplit(api)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    keys = {key.lower() for key, _ in query}
    if "ac" not in keys:
        query.append(("ac", "list"))
    if "pg" not in keys:
        query.append(("pg", "1"))
    target = urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), parts.fragment)
    )
    try:
        body, elapsed = fetch(target, 128 * 1024, timeout=4)
        text = body.decode("utf-8-sig", errors="replace").lstrip()
        return bool(text.startswith(("{", "<"))), elapsed
    except Exception:
        return False, 4_000


def collect_vod(config: dict, max_bytes: int, max_depth: int, child_limit: int) -> tuple[dict, dict]:
    started = time.monotonic()
    found: dict[str, dict] = {}
    retained = 0
    try:
        previous = read_json((OUTPUT / "vod.json").read_bytes())
        for site in previous.get("sites", []):
            if eligible_site(site):
                item = dict(site)
                found[source_key(item)] = item
                retained += 1
    except Exception:
        pass
    feeds = config.get("vodCatalogs", [])
    queue = [(str(url), 0) for url in feeds if isinstance(url, str)]
    visited: set[str] = set()
    failed: list[str] = []
    while queue and len(visited) < child_limit:
        url, depth = queue.pop(0)
        if url in visited or depth > max_depth:
            continue
        visited.add(url)
        try:
            body, elapsed = fetch(url, max_bytes)
            obj = read_json(body)
            for site in obj.get("sites", []):
                if not eligible_site(site):
                    continue
                item = dict(site)
                item.pop("jar", None)
                key = source_key(item)
                if not key:
                    continue
                old = found.get(key)
                if old is None:
                    found[key] = item
                else:
                    # Keep distinct API endpoints under stable unique keys; do not
                    # collapse different sources just because the display key repeats.
                    identity = f"{key}:{hashlib.sha256(str(item.get('api')).encode()).hexdigest()[:8]}"
                    if item.get("api") == old.get("api"):
                        old.update(item)
                    else:
                        item["key"] = identity
                        found[identity] = item
            if depth < max_depth:
                children = obj.get("urls", [])
                for row in children[:child_limit] if isinstance(children, list) else []:
                    child = row.get("url", "") if isinstance(row, dict) else row
                    resolved = urllib.parse.urljoin(url, str(child))
                    if urllib.parse.urlsplit(resolved).scheme in ("http", "https"):
                        queue.append((resolved, depth + 1))
            log("vod", url, f"ok {elapsed}ms; total={len(found)}")
        except Exception as error:  # keep the last good aggregate on an upstream failure
            failed.append(url)
            log("vod", url, f"failed: {type(error).__name__}: {error}")
    if not found:
        raise RuntimeError("VOD update produced no valid HTTP CMS sites")
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        measured = list(pool.map(probe_site, found.values()))
    for item, (responded, elapsed) in zip(found.values(), measured):
        item["xmintvUpdaterProbeMs"] = elapsed if responded else -1
    ordered_sites = list(found.values())
    ordered_sites.sort(key=lambda item: (
        int(item.get("xmintvUpdaterProbeMs", -1)) < 0,
        int(item.get("xmintvUpdaterProbeMs", -1)) if int(item.get("xmintvUpdaterProbeMs", -1)) >= 0 else 2**31,
    ))
    result = {"spider": "", "sites": ordered_sites, "lives": [], "parses": []}
    status = {
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "sourceCount": len(found),
        "retainedLastGood": retained,
        "respondingApis": sum(1 for item in found.values() if int(item.get("xmintvUpdaterProbeMs", -1)) >= 0),
        "feedCount": len(visited),
        "failedFeeds": len(failed),
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }
    return result, status


def title_group(text: str) -> str:
    value = text.strip().strip(",")
    if value and not ADULT.search(value):
        return value[:80]
    return "其他"


def safe_stream(value: str) -> str:
    value = value.strip()
    return value if public_http_url(value.split("|", 1)[0].split("$", 1)[0]) else ""


def parse_playlist(text: str, source: str) -> list[tuple[str, str, str, list[str]]]:
    rows: list[tuple[str, str, str, list[str]]] = []
    group = "其他"
    extinf = ""
    metadata: list[str] = []
    for raw in text.replace("\ufeff", "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            extinf, metadata = line, []
            continue
        if extinf:
            if line.startswith("#"):
                if line.startswith(("#EXTVLCOPT:", "#KODIPROP:", "#EXTHTTP:")):
                    metadata.append(line)
                continue
            stream = safe_stream(line)
            name = extinf.rsplit(",", 1)[-1].strip()
            if stream and name and not ADULT.search(name):
                match = re.search(r'(?:^|\s)group-title="([^"]*)"', extinf)
                row_group = title_group(match.group(1)) if match else group
                rows.append((name[:120], row_group, extinf, metadata + [stream]))
            extinf = ""
            metadata = []
            continue
        if line.lower().endswith(",#genre#"):
            group = title_group(line.rsplit(",", 1)[0])
            continue
        if not line.startswith("#") and "," in line:
            name, values = line.split(",", 1)
            if ADULT.search(name):
                continue
            for value in re.split(r"[#|]", values):
                stream = safe_stream(value)
                if stream:
                    info = f'#EXTINF:-1 group-title="{group}",{name.strip()}'
                    rows.append((name.strip()[:120], group, info, [stream]))
    return rows


def playlist_urls(obj: dict, limit: int) -> list[tuple[str, str]]:
    result = []
    lives = obj.get("lives", [])
    if not isinstance(lives, list):
        return result
    for row in lives:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url", "")).strip()
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
            continue
        if not any(url == item[0] for item in result):
            result.append((url, str(row.get("ua", "")).strip()))
        if len(result) >= limit:
            break
    return result


def load_playlist_feed(url: str, max_bytes: int, child_limit: int
                       ) -> tuple[list[tuple[str, str, str, list[str]]], int, int]:
    body, _ = fetch(url, max_bytes)
    text = body.decode("utf-8-sig", errors="replace")
    if text.lstrip().startswith("{"):
        config = read_json(body)
        rows = []
        failed_children = 0
        for child, user_agent in playlist_urls(config, child_limit):
            try:
                child_body, _ = fetch(child, max_bytes, user_agent)
                rows.extend(parse_playlist(child_body.decode("utf-8-sig", errors="replace"), child))
            except Exception as error:
                log("playlist", child, f"failed: {type(error).__name__}: {error}")
                failed_children += 1
        return rows, len(body), failed_children
    rows = parse_playlist(text, url)
    return rows, len(body), 0


def collect_playlists(urls: list[str], max_bytes: int, child_limit: int,
                      previous_name: str) -> tuple[list[str], dict]:
    started = time.monotonic()
    rows: dict[str, tuple[str, str, str, list[str]]] = {}
    retained = 0
    failed_children = 0
    try:
        existing = (OUTPUT / previous_name).read_text(encoding="utf-8")
        for name, group, info, metadata in parse_playlist(existing, "last-good"):
            key = re.sub(r"[^a-z0-9]+", "", name.casefold())
            if key and key not in rows:
                rows[key] = (name, group, info, metadata)
                retained += 1
    except Exception:
        pass
    failed = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {pool.submit(load_playlist_feed, url, max_bytes, child_limit): url for url in urls}
        for future in concurrent.futures.as_completed(jobs):
            url = jobs[future]
            try:
                parsed, _, child_failures = future.result()
                failed_children += child_failures
                for name, group, info, metadata in parsed:
                    key = re.sub(r"[^a-z0-9]+", "", name.casefold())
                    if not key:
                        continue
                    previous = rows.get(key)
                    if previous is None:
                        rows[key] = (name, group, info, metadata)
                    elif metadata[-1] not in previous[3]:
                        # The player parser accepts repeated EXTINF records for the
                        # same channel, preserving alternate upstream routes.
                        duplicate_key = f"{key}:{hashlib.sha256(metadata[-1].encode()).hexdigest()[:8]}"
                        rows[duplicate_key] = (name, group, info, metadata)
                log("playlist", url, f"ok channels={len(parsed)}")
            except Exception as error:
                failed.append(url)
                log("playlist", url, f"failed: {type(error).__name__}: {error}")
    if not rows:
        raise RuntimeError("playlist update produced no valid channels")
    output = ["#EXTM3U"]
    for name, group, info, metadata in rows.values():
        # Ensure a source's group metadata is present without changing the rest of
        # its EXTINF attributes.
        if "group-title=" not in info:
            info = info.replace(",", f' group-title="{group}",', 1)
        output.append(info)
        output.extend(metadata)
    status = {
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "channelRoutes": len(rows),
        "retainedLastGood": retained,
        "feedCount": len(urls),
        "failedFeeds": len(failed) + failed_children,
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }
    return output, status


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_bytes(data)
    os.replace(temp, path)


def publish(name: str, value: object) -> None:
    data = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if not data.strip():
        raise ValueError(f"{name} empty")
    atomic_write(OUTPUT / name, data)


def main() -> int:
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    max_bytes = int(config.get("maxBytes", 4 * 1024 * 1024))
    depth = int(config.get("maxCatalogDepth", 2))
    children = int(config.get("maxCatalogChildren", 24))
    results = {}
    errors = {}
    try:
        vod, status = collect_vod(config, max_bytes, depth, children)
        publish("vod.json", vod)
        results["vod"] = status
    except Exception as error:
        errors["vod"] = f"{type(error).__name__}: {error}"
        log("vod", "", errors["vod"])
    for name, field in (("television.m3u", "televisionFeeds"), ("live.m3u", "liveFeeds")):
        try:
            feeds = [str(url) for url in config.get(field, []) if isinstance(url, str)]
            playlist, status = collect_playlists(feeds, max_bytes, children, name)
            atomic_write(OUTPUT / name, ("\n".join(playlist) + "\n").encode("utf-8"))
            results[name.removesuffix(".m3u")] = status
        except Exception as error:
            errors[name.removesuffix(".m3u")] = f"{type(error).__name__}: {error}"
            log(name, "", errors[name.removesuffix(".m3u")])
    if not results:
        print("All source groups failed; output snapshots were left untouched.", file=sys.stderr)
        return 1
    report = {
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "results": results,
        "errors": errors,
    }
    publish("status.json", report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
