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
import shutil
import socket
import sys
import subprocess
import time
import types
import xml.etree.ElementTree as ET
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from contextvars import ContextVar
from content_policy import classify, feed_hint, allocate, counts
import catalog_crypto
import television_quality
TELEVISION_METRICS = {}

ACTIVE_RATING = ContextVar("active_rating", default=None)
FEED_RATINGS = {}
RATING_POLICY = None

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "output"
CONFIG = ROOT / "sources.json"
UA = "MinTV-SourceUpdater/1.0"
VOD_MAX_SITES = 500
VOD_MIN_SITES = 100
PLAYLIST_MAX_ROUTES = 3000
PLAYLIST_MIN_ROUTES = 1000
MAX_ROUTES_PER_CHANNEL = 5
MAX_PROBE_ROUTES = 6000
PROBE_TIMEOUT_SECONDS = 4
TELEVISION_DECODE_TIMEOUT_SECONDS = 15
TELEVISION_DECODE_SAMPLE_SECONDS = 8
TELEVISION_RECHECK_HOURS = 12
TELEVISION_PROBE_WORKERS = 16
RETIRE_AFTER_FAILURES = 3
RETIRE_GRACE_HOURS = 24
HEALTH_RETENTION_DAYS = 90
ADULT = re.compile(
    r"(成人|色情|情色|伦理片|番号|麻豆|天美|porn|xxx|adult|javdb|jable|hentai)",
    re.IGNORECASE,
)
RATING_FIELD = "contentRating"


def site_rating(site, hint="unknown"):
    return classify(site, " ".join(str(site.get(key, "")) for key in ("name", "key", "api")), hint)


def row_rating(row):
    match = re.search(r'(?:^|\s)contentRating="([^"]*)"', row[2], re.I)
    return classify({"contentRating": match.group(1)} if match else {},
                    row[0] + " " + row[1])


def catalog_bytes(name):
    return catalog_crypto.decode((OUTPUT / name).read_bytes(), name)


def television_baseline(name):
    """Main and previous are candidates, never assumed playable."""
    rows = {}
    for suffix in ("", ".previous"):
        try:
            text = catalog_crypto.decode((OUTPUT / (name + suffix)).read_bytes(), name).decode("utf-8")
            for row in parse_playlist(text, "last-good", True):
                if row_rating(row) == "unknown" and TELEVISION_HINT.search(row[0]):
                    info = replace_extinf_attribute(row[2], "contentRating", "noadult")
                    row = (row[0], row[1], info, row[3])
                if route_allowed(row, "television"):
                    rows.setdefault((channel_key(row), stream_url(row)), row)
        except (OSError, ValueError, RuntimeError):
            continue
    return list(rows.values())
PLUGIN = re.compile(r"\.(?:jar|apk|dex|js)(?:[?#;]|$)", re.IGNORECASE)
RECORDED_MEDIA = re.compile(
    r"\.(?:mp4|m4v|mkv|avi|mov|wmv|webm)(?:$|[?#|])",
    re.IGNORECASE,
)
TELEVISION_HINT = re.compile(
    r"(?:\bcctv\s*[-+]?\s*\d{1,2}\b|\bcgtn\b|\bcetv\s*[-+]?\s*[1-4]\b|"
    r"中国教育\s*[1-4]\s*台|卫视|电视台|电视频道|频道|"
    r"(?:北京|上海|天津|重庆|广东|浙江|江苏|湖南|湖北|山东|河南|河北|安徽|江西|"
    r"福建|四川|云南|贵州|广西|陕西|山西|辽宁|吉林|黑龙江|甘肃|青海|新疆|"
    r"宁夏|海南|内蒙古|西藏|深圳|厦门|武汉|南京|杭州|成都|西安|青岛|大连|宁波)"
    r"(?:综合|新闻|都市|生活|公共|文体|影视|少儿|经济|教育|科教|法治|财经|体育|农业))",
    re.IGNORECASE,
)
NON_LIVE_GROUP = re.compile(
    r"(?:歌星金曲|dj音乐|历年春晚|电影|影视|电视剧|动漫|点播|合集|mv|"
    r"演唱会|歌曲|音乐|music|movies|lifestyle|travel|religious)",
    re.IGNORECASE,
)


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
    if b'"mintv-catalog"' in body[:256]:
        envelope = json.loads(body)
        body = catalog_crypto.decode(body, envelope.get("catalog", ""))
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
    if (ACTIVE_RATING.get() is None and site_rating(site) == "adult") or any(x in blob for x in ("wexguard", "clbug.com", "扫码", "广告激活")):
        return False
    return True


def source_key(site: dict) -> str:
    return str(site.get("key", "")).strip()


def health_identity(kind: str, identity: str) -> str:
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return f"{kind}:{digest}"


def read_health_state() -> dict:
    try:
        value = read_json((OUTPUT / "health-state.json").read_bytes())
        routes = value.get("routes", {})
        return {"routes": routes if isinstance(routes, dict) else {}}
    except Exception:
        return {"routes": {}}


def update_health_state(kind: str, checks: list[tuple[str, bool, int]]) -> None:
    state = read_health_state()
    routes = state["routes"]
    now = dt.datetime.now(dt.timezone.utc)
    now_text = now.isoformat()
    # Multiple samples in a round are one health transition, not multiple failures.
    for identity, (available, elapsed) in dict(
            (identity, (available, elapsed)) for identity, available, elapsed in checks).items():
        key = health_identity(kind, identity)
        previous = routes.get(key, {})
        if not isinstance(previous, dict):
            previous = {}
        failures = 0 if available else int(previous.get("consecutiveFailures", 0)) + 1
        first_failure = "" if available else previous.get("firstFailureAt", "") or now_text
        try:
            grace_elapsed = (now - dt.datetime.fromisoformat(first_failure)).total_seconds() >= (
                RETIRE_GRACE_HOURS * 3600
            ) if first_failure else False
        except ValueError:
            grace_elapsed = False
        row = {
            "lastCheckedAt": now_text,
            "lastSuccessAt": now_text if available else previous.get("lastSuccessAt", ""),
            "lastLatencyMs": elapsed if available else previous.get("lastLatencyMs", -1),
            "consecutiveFailures": failures,
            "firstFailureAt": first_failure,
            "status": "available" if available else (
                "retired" if failures >= RETIRE_AFTER_FAILURES and grace_elapsed else "quarantined"
            ),
        }
        routes[key] = row
    cutoff = now - dt.timedelta(days=HEALTH_RETENTION_DAYS)
    kept = {}
    for key, value in routes.items():
        if not isinstance(value, dict):
            continue
        try:
            checked = dt.datetime.fromisoformat(str(value.get("lastCheckedAt", "")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if checked >= cutoff:
            kept[key] = value
    state["routes"] = kept
    publish("health-state.json", state)


def retained_candidate(kind: str, identity: str, health: dict | None = None) -> bool:
    """A temporary failure is retained as pending, never counted as verified."""
    return (health if health is not None else read_health_state())["routes"].get(health_identity(kind, identity), {}).get(
        "status", "quarantined"
    ) != "retired"


def recent_success(kind: str, identity: str, health: dict | None = None,
                   now: dt.datetime | None = None,
                   max_age_hours: int = TELEVISION_RECHECK_HOURS) -> bool:
    """Reuse a recent successful probe for bounded scheduled refreshes only."""
    record = (health if health is not None else read_health_state())["routes"].get(
        health_identity(kind, identity), {}
    )
    if not isinstance(record, dict) or record.get("status") != "available":
        return False
    try:
        checked = dt.datetime.fromisoformat(
            str(record.get("lastCheckedAt", "")).replace("Z", "+00:00")
        )
    except (TypeError, ValueError):
        return False
    current = now or dt.datetime.now(dt.timezone.utc)
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=dt.timezone.utc)
    age = (current - checked).total_seconds()
    return 0 <= age <= max(0, max_age_hours) * 3600


def retry_deferred(kind: str, identity: str, health: dict | None = None,
                   now: dt.datetime | None = None) -> bool:
    """Back off repeatedly failing TV routes instead of probing them every hour."""
    record = (health if health is not None else read_health_state())["routes"].get(
        health_identity(kind, identity), {}
    )
    if not isinstance(record, dict) or record.get("status") == "available":
        return False
    try:
        checked = dt.datetime.fromisoformat(
            str(record.get("lastCheckedAt", "")).replace("Z", "+00:00")
        )
    except (TypeError, ValueError):
        return False
    current = now or dt.datetime.now(dt.timezone.utc)
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=dt.timezone.utc)
    age = (current - checked).total_seconds()
    failures = max(1, int(record.get("consecutiveFailures", 1)))
    delay_hours = 24 if record.get("status") == "retired" else min(
        6, 2 ** (failures - 1)
    )
    return 0 <= age < delay_hours * 3600


def valid_cms_response(body: bytes) -> bool:
    text = body.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return False
    try:
        value = json.loads(text)
        if not isinstance(value, dict):
            return False
        rows = value.get("list")
        if isinstance(rows, list) and rows:
            return any(isinstance(row, dict) for row in rows)
        # Some CMS endpoints return a non-empty category/list envelope with a
        # total count but omit the rows on the first page. Accept only a
        # recognizable CMS shape, not arbitrary JSON or an HTML error page.
        return any(key in value for key in ("class", "class_list", "classlist")) and (
            bool(value.get("class") or value.get("class_list") or value.get("classlist"))
        )
    except json.JSONDecodeError:
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            return False
        tag = root.tag.rsplit("}", 1)[-1].lower()
        return tag in {"rss", "root"} and any(
            node.tag.rsplit("}", 1)[-1].lower() in {"video", "list", "class"}
            for node in root.iter()
        )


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
        body, elapsed = fetch(target, 128 * 1024, timeout=PROBE_TIMEOUT_SECONDS)
        return valid_cms_response(body), elapsed
    except Exception:
        return False, PROBE_TIMEOUT_SECONDS * 1000


def isolated_site_probe(site: dict) -> tuple[bool, int]:
    try:
        return probe_site(site)
    except Exception:
        return False, PROBE_TIMEOUT_SECONDS * 1000


def _collect_vod(config: dict, max_bytes: int, max_depth: int, child_limit: int,
                limits: dict | None = None) -> tuple[dict, dict]:
    limits = limits or {}
    max_sites = max(1, min(500, int(limits.get("vodMaxSites", VOD_MAX_SITES))))
    min_sites = max(1, min(max_sites, int(limits.get("vodMinSites", VOD_MIN_SITES))))
    started = time.monotonic()
    found: dict[str, dict] = {}
    previous_keys: set[str] = set()
    try:
        previous = read_json((OUTPUT / "vod.json").read_bytes())
        for site in previous.get("sites", []):
            if eligible_site(site):
                item = dict(site)
                item["contentRating"] = site_rating(item)
                if ACTIVE_RATING.get() and item["contentRating"] != ACTIVE_RATING.get():
                    continue
                found[source_key(item)] = item
                previous_keys.add(source_key(item))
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
                item["contentRating"] = site_rating(item, feed_hint(url, FEED_RATINGS))
                if ACTIVE_RATING.get() and item["contentRating"] != ACTIVE_RATING.get():
                    continue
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
                        parent_hint = feed_hint(url, FEED_RATINGS)
                        if feed_hint(resolved, FEED_RATINGS) == "unknown" and parent_hint != "unknown":
                            FEED_RATINGS[resolved] = parent_hint
                        queue.append((resolved, depth + 1))
            log("vod", url, f"ok {elapsed}ms; total={len(found)}")
        except Exception as error:  # keep the last good aggregate on an upstream failure
            failed.append(url)
            log("vod", url, f"failed: {type(error).__name__}: {error}")
    candidates = list(found.values())
    candidates.sort(key=lambda item: (
        0 if source_key(item) in previous_keys else 1,
        int(item.get("xmintvUpdaterProbeMs", 2**31))
        if str(item.get("xmintvUpdaterProbeMs", "")).isdigit() else 2**31,
    ))
    probe_limit = max(max_sites, min(MAX_PROBE_ROUTES, int(limits.get("maxProbeRoutes", max_sites * 4))))
    candidates = candidates[:probe_limit]
    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        measured = list(pool.map(isolated_site_probe, candidates))
    validated = []
    health_checks = []
    for item, (responded, elapsed) in zip(candidates, measured):
        item["xmintvUpdaterProbeMs"] = elapsed if responded else -1
        item["xmintvUpdaterValidatedAt"] = dt.datetime.now(dt.timezone.utc).isoformat() if responded else ""
        health_checks.append((source_key(item) + "\n" + str(item.get("api", "")), responded, elapsed))
        if responded:
            validated.append(item)
    update_health_state("vod", health_checks)
    health = read_health_state()
    validated.sort(key=lambda item: (
        int(item.get("xmintvUpdaterProbeMs", 2**31)),
        source_key(item).casefold(),
    ))
    retained = []
    for item, (responded, _) in zip(candidates, measured):
        if not responded and source_key(item) in previous_keys and retained_candidate(
                "vod", source_key(item) + "\n" + str(item.get("api", "")), health):
            item["xmintvUpdaterState"] = "pending"
            retained.append(item)
    for item in validated:
        item["xmintvUpdaterState"] = "available"
    ordered_sites = (validated + retained)[:max_sites]
    status = {
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "candidateCount": len(candidates),
        "sourceCount": len(ordered_sites),
        "retainedLastGoodCandidates": len(previous_keys),
        "respondingApis": len(validated),
        "availableCount": min(len(validated), max_sites),
        "pendingCount": max(0, len(ordered_sites) - len(validated)),
        "addedCount": sum(source_key(item) not in previous_keys for item in ordered_sites),
        "retiredOrReplacedCount": len(previous_keys - {source_key(item) for item in ordered_sites}),
        "belowMinimum": len(validated) < min_sites,
        "outcome": "partial" if failed or retained or len(validated) < min_sites else "complete",
        "minimumRequired": min_sites,
        "maximumAllowed": max_sites,
        "feedCount": len(visited),
        "failedFeeds": len(failed),
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }
    if not validated:
        raise RuntimeError(
            f"VOD has no successfully validated sources; "
            f"candidateCount={len(candidates)}, retainedLastGoodCandidates={len(previous_keys)}, "
            f"feedCount={len(visited)}, failedFeeds={len(failed)}; keeping last-good"
        )
    result = {"spider": "", "sites": ordered_sites, "lives": [], "parses": []}
    return result, status


def title_group(text: str) -> str:
    value = text.strip().strip(",")
    if value:
        return value[:80]
    return "其他"


def safe_stream(value: str) -> str:
    value = value.strip()
    return value if public_http_url(value.split("|", 1)[0].split("$", 1)[0]) else ""


def parse_playlist(text: str, source: str, include_rated: bool = False) -> list[tuple[str, str, str, list[str]]]:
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
            if stream and name and (include_rated or ACTIVE_RATING.get() is not None or not ADULT.search(name)):
                match = re.search(r'(?:^|\s)group-title="([^"]*)"', extinf)
                row_group = title_group(match.group(1)) if match else group
                if include_rated or ACTIVE_RATING.get() is not None:
                    existing = re.search(r'(?:^|\s)contentRating="([^"]*)"', extinf, re.I)
                    rating = classify({"contentRating": existing.group(1)} if existing else {},
                                      name + " " + row_group, feed_hint(source, FEED_RATINGS))
                    extinf = replace_extinf_attribute(extinf, "contentRating", rating)
                if source == "last-good":
                    extinf = set_extinf_attribute(
                        extinf, "xmintv-origin", playlist_origin(source)
                    )
                else:
                    extinf = replace_extinf_attribute(
                        extinf, "xmintv-origin", playlist_origin(source)
                    )
                rows.append((name[:120], row_group, extinf, metadata + [stream]))
            extinf = ""
            metadata = []
            continue
        if line.lower().endswith(",#genre#"):
            group = title_group(line.rsplit(",", 1)[0])
            continue
        if not line.startswith("#") and "," in line:
            name, values = line.split(",", 1)
            if not include_rated and ACTIVE_RATING.get() is None and ADULT.search(name):
                continue
            for value in re.split(r"[#|]", values):
                stream = safe_stream(value)
                if stream:
                    info = f'#EXTINF:-1 group-title="{group}",{name.strip()}'
                    if include_rated or ACTIVE_RATING.get() is not None:
                        info = replace_extinf_attribute(info, "contentRating",
                            classify({}, name + " " + group, feed_hint(source, FEED_RATINGS)))
                    if source == "last-good":
                        info = set_extinf_attribute(
                            info, "xmintv-origin", playlist_origin(source)
                        )
                    else:
                        info = replace_extinf_attribute(
                            info, "xmintv-origin", playlist_origin(source)
                        )
                    rows.append((name.strip()[:120], group, info, [stream]))
    return rows


def playlist_urls(obj: dict, limit: int, base_url: str = "",
                  include_pattern: str = "") -> list[tuple[str, str]]:
    result = []
    include = re.compile(include_pattern, re.IGNORECASE) if include_pattern else None
    lives = obj.get("lives", [])
    if not isinstance(lives, list):
        return result
    for row in lives:
        if not isinstance(row, dict):
            continue
        raw_url = str(row.get("url", "")).strip()
        url = urllib.parse.urljoin(base_url, raw_url)
        parsed = urllib.parse.urlsplit(url)
        if not public_http_url(url) or parsed.username:
            continue
        if include and not include.search(raw_url + " " + url + " " + str(row.get("name", ""))):
            continue
        if not any(url == item[0] for item in result):
            result.append((url, str(row.get("ua", "")).strip()))
        if len(result) >= limit:
            break
    return result


def load_playlist_feed(url: str, max_bytes: int, child_limit: int,
                       live_profile_pattern: str = ""
                       ) -> tuple[list[tuple[str, str, str, list[str]]], int, int]:
    body, _ = fetch(url, max_bytes)
    text = body.decode("utf-8-sig", errors="replace")
    if text.lstrip().startswith("{"):
        config = read_json(body)
        rows = []
        failed_children = 0
        for child, user_agent in playlist_urls(
            config, child_limit, url, live_profile_pattern
        ):
            try:
                child_body, _ = fetch(child, max_bytes, user_agent)
                child_hint = feed_hint(child, FEED_RATINGS)
                parent_hint = feed_hint(url, FEED_RATINGS)
                if child_hint == "unknown" and parent_hint != "unknown":
                    FEED_RATINGS[child] = parent_hint
                rows.extend(parse_playlist(child_body.decode("utf-8-sig", errors="replace"), child, True))
            except Exception as error:
                log("playlist", child, f"failed: {type(error).__name__}: {error}")
                failed_children += 1
        return rows, len(body), failed_children
    rows = parse_playlist(text, url, True)
    return rows, len(body), 0


def channel_key(row: tuple[str, str, str, list[str]]) -> str:
    name, _, info, _ = row
    tvg = re.search(r'(?:^|\s)tvg-id="([^"]+)"', info, re.IGNORECASE)
    identity = tvg.group(1) if tvg else name
    return re.sub(r"[^\w]+", "", identity.casefold(), flags=re.UNICODE) or \
        re.sub(r"[^\w]+", "", name.casefold(), flags=re.UNICODE)


def television_coverage_key(row: tuple[str, str, str, list[str]]) -> str:
    """Normalize common CCTV aliases for an explicit per-channel coverage report."""
    name, _, info, _ = row
    tvg = re.search(r'(?:^|\s)tvg-id="([^"]+)"', info, re.IGNORECASE)
    value = (tvg.group(1) if tvg else name).casefold()
    match = re.search(r"cctv\s*[-_]?\s*(\d{1,2})", value)
    return f"cctv{int(match.group(1))}" if match else channel_key(row)


def stream_url(row: tuple[str, str, str, list[str]]) -> str:
    value = row[3][-1] if row[3] else ""
    return value.split("|", 1)[0].split("$", 1)[0].strip()


def playlist_origin(source: str) -> str:
    """Make a stable origin label without copying feed query tokens into output."""
    if source == "last-good":
        return "last-good"
    try:
        parsed = urllib.parse.urlsplit(source)
        host = parsed.hostname or ""
        path = [part for part in parsed.path.split("/") if part]
        if host == "raw.githubusercontent.com" and len(path) >= 2:
            suffix = "/".join(path[:2])
        elif host.endswith("jsdelivr.net") and len(path) >= 3 and path[0] == "gh":
            suffix = "/".join(path[1:3]).split("@", 1)[0]
        else:
            suffix = "/".join(path[-2:])
        value = f"{host}/{suffix}" if suffix else host
        return re.sub(r"[^A-Za-z0-9._:/-]", "_", value)[:120] or "unknown"
    except (TypeError, ValueError):
        return "unknown"


def set_extinf_attribute(info: str, name: str, value: str) -> str:
    if not info.startswith("#EXTINF:") or not value:
        return info
    comma = info.find(",")
    if comma < 0:
        return info
    prefix = info[:comma]
    if re.search(rf'(?:^|\s){re.escape(name)}="[^"]*"', prefix, re.IGNORECASE):
        return info
    return f'{prefix} {name}="{value}"{info[comma:]}'


def replace_extinf_attribute(info: str, name: str, value: str) -> str:
    if not info.startswith("#EXTINF:") or not value:
        return info
    comma = info.find(",")
    if comma < 0:
        return info
    prefix = re.sub(rf'\s+{re.escape(name)}="[^"]*"', "", info[:comma],
                    flags=re.IGNORECASE)
    return f'{prefix} {name}="{value}"{info[comma:]}'


def route_allowed(row: tuple[str, str, str, list[str]], kind: str) -> bool:
    """Reject obvious cross-category/prerecorded entries before network probing."""
    name, group, _, _ = row
    if ACTIVE_RATING.get() and row_rating(row) != ACTIVE_RATING.get():
        return False
    url = stream_url(row)
    if not url or RECORDED_MEDIA.search(urllib.parse.urlsplit(url).path):
        return False
    label = f"{name} {group} {row[2]}"
    if kind == "television":
        # Television feeds also contain legitimate regional stations with generic
        # names/groups. Keep those when they are not clearly VOD/music/program
        # recordings; obvious CCTV/satellite/local stations pass via the hint.
        return bool(TELEVISION_HINT.search(label)) or not NON_LIVE_GROUP.search(
            f"{name} {group}"
        )
    if kind == "live":
        return not TELEVISION_HINT.search(label) and not NON_LIVE_GROUP.search(group)
    return True


def fetch_probe(url: str, max_bytes: int = 256 * 1024,
                headers: dict[str, str] | None = None) -> tuple[bytes, str]:
    if not public_http_url(url):
        raise ValueError("unsupported media URL")
    validate_public_resolution(url)
    request_headers = {
        "User-Agent": UA,
        "Accept": "*/*",
        "Range": f"bytes=0-{max_bytes - 1}",
    }
    for key, value in (headers or {}).items():
        if key and value and not any(char in key + value for char in "\r\n"):
            request_headers[key] = value[:2048]
    request = urllib.request.Request(
        request_url(url),
        headers=request_headers,
    )
    with HTTP.open(request, timeout=PROBE_TIMEOUT_SECONDS) as response:
        if response.status < 200 or response.status >= 300:
            raise OSError(f"HTTP {response.status}")
        if not public_http_url(response.geturl()):
            raise ValueError("redirected to a non-public media URL")
        body = response.read(max_bytes)
        content_type = response.headers.get("Content-Type", "").lower()
    if not body:
        raise ValueError("empty media response")
    return body, content_type


def media_segment_valid(body: bytes, content_type: str) -> bool:
    transport_stream = len(body) > 376 and body[0] == 0x47 and body[188] == 0x47
    mp4 = len(body) > 8 and body[4:8] in (b"ftyp", b"styp", b"moof", b"mdat")
    aac = len(body) > 7 and body[0] == 0xFF and (body[1] & 0xF6) == 0xF0
    mp3 = body.startswith(b"ID3") or (
        len(body) > 2 and body[0] == 0xFF and (body[1] & 0xE0) == 0xE0
    )
    return (
        content_type.startswith(("video/", "audio/"))
        or transport_stream
        or mp4
        or aac
        or mp3
    )


def probe_headers(row: tuple[str, str, str, list[str]]) -> dict[str, str]:
    """Read common TVBox/M3U request headers without executing source metadata."""
    headers: dict[str, str] = {}
    info = row[2]
    for attribute, header in (
        ("http-user-agent", "User-Agent"),
        ("http-useragent", "User-Agent"),
        ("http-referrer", "Referer"),
        ("http-referer", "Referer"),
        ("http-origin", "Origin"),
    ):
        match = re.search(rf'(?:^|\s){re.escape(attribute)}="([^"]*)"', info, re.IGNORECASE)
        if match:
            headers[header] = match.group(1)
    for metadata in row[3]:
        if metadata.startswith("#EXTHTTP:"):
            try:
                value = json.loads(metadata.partition(":")[2])
            except (TypeError, json.JSONDecodeError):
                value = {}
            if isinstance(value, dict):
                headers.update({str(key): str(item) for key, item in value.items()})
        elif metadata.startswith("#EXTVLCOPT:"):
            option = metadata.partition(":")[2]
            key, separator, value = option.partition("=")
            if separator:
                normalized = key.strip().lower()
                if normalized == "http-user-agent":
                    headers["User-Agent"] = value.strip()
                elif normalized in ("http-referrer", "http-referer"):
                    headers["Referer"] = value.strip()
                elif normalized == "http-cookie":
                    headers["Cookie"] = value.strip()
                elif normalized == "http-origin":
                    headers["Origin"] = value.strip()

    raw_url = row[3][-1] if row[3] else ""
    _, marker, options = raw_url.partition("|")
    if marker:
        for key, value in urllib.parse.parse_qsl(options, keep_blank_values=True):
            normalized = key.strip().lower()
            if normalized in ("user-agent", "ua"):
                headers["User-Agent"] = value
            elif normalized in ("referer", "referrer"):
                headers["Referer"] = value
            elif normalized == "cookie":
                headers["Cookie"] = value
    return headers


def probe_stream(url: str, headers: dict[str, str] | None = None) -> tuple[bool, int]:
    started = time.monotonic()
    try:
        if RECORDED_MEDIA.search(urllib.parse.urlsplit(url).path):
            return False, 0
        body, content_type = fetch_probe(url, headers=headers)
        text = body.decode("utf-8", errors="ignore").lstrip("\ufeff \r\n\t")
        if not text.startswith("#EXTM3U"):
            if content_type.startswith(("video/mp4", "video/quicktime")) \
                    or (len(body) > 8 and body[4:8] in (b"ftyp", b"styp")):
                return False, int((time.monotonic() - started) * 1000)
            return media_segment_valid(body, content_type), int((time.monotonic() - started) * 1000)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not any(line.startswith("#EXT-X-") for line in lines):
            return False, int((time.monotonic() - started) * 1000)
        child_url = url
        child_lines = lines
        variant = ""
        for index, line in enumerate(lines):
            if line.startswith("#EXT-X-STREAM-INF:"):
                variant = next((candidate for candidate in lines[index + 1:]
                                if not candidate.startswith("#")), "")
                break
        if variant:
            child_url = urllib.parse.urljoin(url, variant)
            child_body, child_type = fetch_probe(child_url, headers=headers)
            child_text = child_body.decode("utf-8", errors="ignore").lstrip("\ufeff \r\n\t")
            if not child_text.startswith("#EXTM3U"):
                return media_segment_valid(child_body, child_type), int((time.monotonic() - started) * 1000)
            child_lines = [line.strip() for line in child_text.splitlines() if line.strip()]
        if not any(line.startswith("#EXT-X-") for line in child_lines):
            return False, int((time.monotonic() - started) * 1000)
        segments = [line for line in child_lines if not line.startswith("#")][:2]
        if not segments:
            return False, int((time.monotonic() - started) * 1000)
        # A second segment catches playlists that are readable but already stale
        # or failing at the next media request.
        for segment in segments:
            segment_url = urllib.parse.urljoin(child_url, segment)
            segment_body, segment_type = fetch_probe(segment_url, 64 * 1024, headers=headers)
            if not media_segment_valid(segment_body, segment_type):
                return False, int((time.monotonic() - started) * 1000)
        return True, int((time.monotonic() - started) * 1000)
    except Exception:
        return False, int((time.monotonic() - started) * 1000)


def probe_television_video(url: str, headers: dict[str, str] | None = None,
                           duration_seconds: int = TELEVISION_DECODE_SAMPLE_SECONDS
                           ) -> tuple[bool, int]:
    """Require FFmpeg to decode video frames during a short TV sample.

    A readable HLS manifest or audio segment is insufficient evidence for a
    television picture route. This point-in-time sample does not prove future
    availability, sustained playback or channel identity.
    """
    started = time.monotonic()
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False, int((time.monotonic() - started) * 1000)
    args = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
        "-progress", "pipe:1",
        "-rw_timeout", str(TELEVISION_DECODE_TIMEOUT_SECONDS * 1_000_000),
    ]
    if headers:
        args.extend(["-headers", "".join(f"{key}: {value}\r\n" for key, value in headers.items())])
    args.extend([
        "-i", request_url(url), "-map", "0:v:0", "-an", "-sn",
        "-t", str(max(1, duration_seconds)), "-f", "null", "-",
    ])
    try:
        result = subprocess.run(
            args, capture_output=True, text=True,
            timeout=max(TELEVISION_DECODE_TIMEOUT_SECONDS + 2,
                        duration_seconds + TELEVISION_DECODE_TIMEOUT_SECONDS),
            check=False,
        )
        decoded_frames = [
            int(value) for value in re.findall(r"(?m)^frame=(\d+)\s*$", result.stdout or "")
        ]
        decoded_times_us = [
            int(value) for value in re.findall(
                r"(?m)^out_time_us=(\d+)\s*$", result.stdout or ""
            )
        ]
        required_time_us = max(5, duration_seconds - 3) * 1_000_000
        valid = (
            result.returncode == 0 and bool(decoded_frames) and max(decoded_frames) > 0
            and bool(decoded_times_us) and max(decoded_times_us) >= required_time_us
        )
    except (OSError, subprocess.TimeoutExpired):
        valid = False
    return valid, int((time.monotonic() - started) * 1000)


def probe_routes(rows: list[tuple[str, str, str, list[str]]],
                 label: str, kind: str = ""
                 ) -> tuple[dict[str, tuple[bool, int]], list[tuple[str, bool, int]]]:
    """Probe a batch concurrently while emitting bounded progress updates."""
    if not rows:
        return {}, []
    measured_by_url: dict[str, tuple[bool, int]] = {}
    checks = []
    completed = 0
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=TELEVISION_PROBE_WORKERS if kind == "television" else 32) as pool:
        jobs = {
            pool.submit(
                probe_television_route if kind == "television" else probe_stream,
                *([types.SimpleNamespace(**globals()), stream_url(row), probe_headers(row)]
                  if kind == "television" else [stream_url(row), probe_headers(row)]),
            ): row
            for row in rows
        }
        for future in concurrent.futures.as_completed(jobs):
            row = jobs[future]
            url = stream_url(row)
            try:
                result = future.result()
                valid, elapsed = result[:2]
                if kind == "television":
                    TELEVISION_METRICS[url] = result[2]
            except Exception:
                valid, elapsed = False, PROBE_TIMEOUT_SECONDS * 1000
            measured_by_url[url] = (valid, elapsed)
            checks.append((url, valid, elapsed))
            completed += 1
            if completed % 250 == 0 or completed == len(rows):
                log("probe", "", f"{label} {completed}/{len(rows)} completed")
    return measured_by_url, checks


def probe_television_route(api, url: str, headers: dict[str, str]) -> tuple[bool, int, dict]:
    """Keep one detector contract between candidate, history and retry probes."""
    result = television_quality.TelevisionRouteProbe(api).probe(url, headers)
    return result.available, result.elapsed_ms, result.details


def select_playlist_routes(rows: list[tuple[str, str, str, list[str]]],
                           probe_results: dict[str, tuple[bool, int]],
                           max_routes: int,
                           max_per_channel: int) -> list[tuple[str, str, str, list[str]]]:
    ranked = []
    seen = set()
    for row in rows:
        url = stream_url(row)
        identity = (channel_key(row), url)
        if not url or identity in seen:
            continue
        seen.add(identity)
        valid, elapsed = probe_results.get(url, (False, PROBE_TIMEOUT_SECONDS * 1000))
        if valid:
            ranked.append((elapsed, row))
    ranked.sort(key=lambda item: (item[0], channel_key(item[1]), stream_url(item[1])))
    result = []
    per_channel: dict[str, int] = {}
    for _, row in ranked:
        identity = channel_key(row)
        count = per_channel.get(identity, 0)
        if count >= max_per_channel:
            continue
        result.append(row)
        per_channel[identity] = count + 1
        if len(result) >= max_routes:
            break
    return result


def fair_channel_order(rows: list[tuple[str, str, str, list[str]]]
                       ) -> list[tuple[str, str, str, list[str]]]:
    """Interleave routes so a bounded probe batch covers more channels."""
    groups: dict[str, list[tuple[str, str, str, list[str]]]] = {}
    for row in rows:
        groups.setdefault(channel_key(row), []).append(row)
    ordered = []
    for index in range(max((len(group) for group in groups.values()), default=0)):
        ordered.extend(group[index] for group in groups.values() if index < len(group))
    return ordered


def cap_playlist_snapshot(text: str, max_routes: int,
                          max_per_channel: int, kind: str = "") -> list[str]:
    """Migrate a last-good snapshot to current structural caps without probing it."""
    rows = parse_playlist(text, "last-good")
    selected = []
    seen = set()
    per_channel: dict[str, int] = {}
    for row in rows:
        if kind and not route_allowed(row, kind):
            continue
        channel = channel_key(row)
        url = stream_url(row)
        identity = (channel, url)
        if not channel or not url or identity in seen:
            continue
        seen.add(identity)
        if per_channel.get(channel, 0) >= max_per_channel:
            continue
        selected.append(row)
        per_channel[channel] = per_channel.get(channel, 0) + 1
        if len(selected) >= max_routes:
            break
    output = ["#EXTM3U"]
    for _, group, info, metadata in selected:
        if "group-title=" not in info:
            info = info.replace(",", f' group-title="{group}",', 1)
        output.append(info)
        output.extend(metadata)
    return output


def mark_probe_latency(row: tuple[str, str, str, list[str]], elapsed: int
                       ) -> tuple[str, str, str, list[str]]:
    """Expose this run's measured response time as a harmless M3U attribute."""
    name, group, info, metadata = row
    if not info.startswith("#EXTINF:"):
        return row
    comma = info.find(",")
    if comma < 0:
        return row
    info = re.sub(r'\s+xmintv-probe-ms="\d+"', "", info[:comma]) + info[comma:]
    comma = info.find(",")
    info = f'{info[:comma]} xmintv-probe-ms="{max(0, elapsed)}"{info[comma:]}'
    return name, group, info, metadata


def mark_probe_state(row: tuple[str, str, str, list[str]], kind: str,
                     probe_state: str = "sampled-readable",
                     probe_scope: str = "transport-sample"
                     ) -> tuple[str, str, str, list[str]]:
    """Expose the server check level separately from semantic identity proof."""
    name, group, info, metadata = row
    info = replace_extinf_attribute(info, "xmintv-probe-state", probe_state)
    info = replace_extinf_attribute(info, "xmintv-probe-scope", probe_scope)
    if kind == "television":
        info = replace_extinf_attribute(info, "xmintv-identity-state", "pending")
    return name, group, info, metadata


def stamp_playlist(output: list[str], status: dict) -> list[str]:
    content_hash = hashlib.sha256(("\n".join(output[1:]) + "\n").encode("utf-8")).hexdigest()
    status["version"] = content_hash[:16]
    status["contentSha256"] = content_hash
    output[0] = (
        f'#EXTM3U xmintv-version="{status["version"]}" '
        f'xmintv-content-sha256="{content_hash}"'
    )
    return output


def _collect_playlists(urls: list[str], max_bytes: int, child_limit: int,
                      previous_name: str, max_routes: int = PLAYLIST_MAX_ROUTES,
                      min_routes: int = PLAYLIST_MIN_ROUTES,
                      max_per_channel: int = MAX_ROUTES_PER_CHANNEL,
                      max_probe_routes: int = MAX_PROBE_ROUTES,
                      kind: str = "",
                      live_profile_pattern: str = "") -> tuple[list[str], dict]:
    started = time.monotonic()
    if kind == "television":
        TELEVISION_METRICS.clear()
    previous_rows: dict[tuple[str, str], tuple[str, str, str, list[str]]] = {}
    existing_snapshot = (OUTPUT / previous_name).is_file() or (
        kind == "television" and (OUTPUT / (previous_name + ".previous")).is_file())
    if existing_snapshot:
        try:
            for row in (television_baseline(previous_name) if kind == "television" else
                        parse_playlist(catalog_bytes(previous_name).decode("utf-8"), "last-good")):
                if kind and not route_allowed(row, kind):
                    continue
                key = (channel_key(row), stream_url(row))
                if all(key) and key not in previous_rows:
                    previous_rows[key] = row
        except Exception as error:
            log("playlist", previous_name, f"last-good parse failed: {type(error).__name__}")

    # Verify the complete existing snapshot first. The configured budget then
    # applies to newly discovered candidates, so fresh routes cannot evict old
    # routes before those old routes have actually been rechecked.
    if kind == "television":
        health_state = read_health_state()
        now = dt.datetime.now(dt.timezone.utc)
        try:
            configured_recheck_hours = json.loads(
                CONFIG.read_text(encoding="utf-8")
            ).get("limits", {}).get(
                "televisionRecheckHours", TELEVISION_RECHECK_HOURS
            )
            recheck_hours = max(1, int(configured_recheck_hours))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            recheck_hours = TELEVISION_RECHECK_HOURS
        recent_rows = [
            row for row in previous_rows.values()
            if recent_success(kind, stream_url(row), health_state, now, recheck_hours)
        ]
        recent_urls = {stream_url(row) for row in recent_rows}
        old_results = {url: (True, int(health_state["routes"].get(
            health_identity(kind, url), {}
        ).get("lastLatencyMs", 0))) for url in recent_urls}
        deferred_old_rows = [
            row for row in previous_rows.values()
            if stream_url(row) not in recent_urls
            and retry_deferred(kind, stream_url(row), health_state, now)
        ]
        deferred_old_urls = {stream_url(row) for row in deferred_old_rows}
        stale_rows = [
            row for row in previous_rows.values()
            if stream_url(row) not in recent_urls | deferred_old_urls
        ]
        probed_old, health_checks = probe_routes(stale_rows, "last-good", kind)
        old_results.update(probed_old)
        old_results.update({url: (False, 0) for url in deferred_old_urls})
    else:
        recent_urls = set()
        old_results, health_checks = probe_routes(list(previous_rows.values()), "last-good", kind)
    previous_valid = sum(1 for valid, _ in old_results.values() if valid)

    rows = dict(previous_rows)
    failed_children = 0
    failed = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {
            pool.submit(
                load_playlist_feed, url, max_bytes, child_limit,
                live_profile_pattern if kind == "live" else "",
            ): url
            for url in urls
        }
        for future in concurrent.futures.as_completed(jobs):
            url = jobs[future]
            try:
                parsed, _, child_failures = future.result()
                failed_children += child_failures
                for row in parsed:
                    if kind and not route_allowed(row, kind):
                        continue
                    key = (channel_key(row), stream_url(row))
                    if all(key):
                        rows.setdefault(key, row)
                log("playlist", url, f"ok channels={len(parsed)}")
            except Exception as error:
                failed.append(url)
                log("playlist", url, f"failed: {type(error).__name__}: {error}")
    fresh_rows = [
        row for key, row in rows.items()
        if key not in previous_rows
    ]
    if kind == "television":
        fresh_rows = fair_channel_order(fresh_rows)
    fresh_budget = max(0, max_probe_routes - len(previous_rows))
    if len(fresh_rows) > fresh_budget:
        fresh_rows = fresh_rows[:fresh_budget]
    if kind == "television":
        deferred_fresh_urls = {
            stream_url(row) for row in fresh_rows
            if retry_deferred(kind, stream_url(row), health_state, now)
        }
        rows_to_probe = [
            row for row in fresh_rows if stream_url(row) not in deferred_fresh_urls
        ]
    else:
        deferred_fresh_urls = set()
        rows_to_probe = fresh_rows
    fresh_results, fresh_checks = probe_routes(rows_to_probe, "new-candidates", kind)
    fresh_results.update({url: (False, 0) for url in deferred_fresh_urls})
    health_checks.extend(fresh_checks)
    probe_results = {**old_results, **fresh_results}
    candidates = list(previous_rows.values()) + fresh_rows
    selected = select_playlist_routes(candidates, probe_results, max_routes, max_per_channel)
    if kind == "television":
        selected = television_quality.rank(types.SimpleNamespace(**globals()), candidates, probe_results,
                                           max_routes, max_per_channel, TELEVISION_METRICS)
    update_health_state(
        previous_name.removesuffix(".m3u"),
        health_checks,
    )
    verified_urls = {stream_url(row) for row in selected}
    verified_count = len(selected)
    health = read_health_state()
    pending_rows = [] if kind == "television" else [
        row for row in previous_rows.values()
        if stream_url(row) not in verified_urls
        and retained_candidate(kind or previous_name.removesuffix(".m3u"), stream_url(row), health)
    ]
    pending_urls = {stream_url(row) for row in pending_rows}
    if pending_rows:
        selected = select_playlist_routes(
            selected + pending_rows,
            {**{url: (True, 2**40) for url in pending_urls},
             **{stream_url(row): (True, probe_results.get(stream_url(row), (True, 0))[1])
                for row in selected}},
            max_routes, max_per_channel,
        )
    configured_channels = []
    if kind == "television":
        try:
            configured_channels = json.loads(CONFIG.read_text(encoding="utf-8")).get(
                "requiredTelevisionChannels", []
            )
        except (OSError, json.JSONDecodeError):
            configured_channels = []
    coverage_counts: dict[str, int] = {}
    channel_candidate_counts: dict[str, int] = {}
    for row in candidates:
        coverage_key = television_coverage_key(row)
        channel_candidate_counts[coverage_key] = channel_candidate_counts.get(coverage_key, 0) + 1
    for row in selected:
        if stream_url(row) in pending_urls:
            continue
        coverage_key = television_coverage_key(row)
        coverage_counts[coverage_key] = coverage_counts.get(coverage_key, 0) + 1
    missing_required_channels = [
        channel for channel in configured_channels if coverage_counts.get(channel, 0) == 0
    ]
    status = {
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "candidateRoutes": len(candidates),
        "previousRoutes": len(previous_rows),
        "previousAvailableRoutes": previous_valid,
        "recentlyVerifiedRoutesReused": len(recent_urls) if kind == "television" else 0,
        "historicalRoutesRechecked": len(stale_rows)
            if kind == "television" else len(previous_rows),
        "historicalRoutesDeferredByCooldown": len(deferred_old_urls)
            if kind == "television" else 0,
        "freshCandidates": len(rows) - len(previous_rows),
        "freshProbedRoutes": len(fresh_rows),
        "freshActuallyProbedRoutes": len(rows_to_probe),
        "freshProbeSkippedByCooldown": len(deferred_fresh_urls),
        "freshAvailableRoutes": sum(1 for valid, _ in fresh_results.values() if valid),
        "freshProbeSkippedByBudget": max(0, len(rows) - len(previous_rows) - len(fresh_rows)),
        "channelRoutes": len(selected),
        "channels": len({channel_key(row) for row in selected}),
        "requiredChannelCoverage": {
            "required": configured_channels,
            "present": [channel for channel in configured_channels if coverage_counts.get(channel, 0)],
            "missing": missing_required_channels,
        } if kind == "television" else None,
        "routeCoverage": {
            "targetPerChannel": max_per_channel,
            "channelsWithTarget": sum(
                1 for channel, count in channel_candidate_counts.items()
                if coverage_counts.get(channel, 0) >= max_per_channel
            ),
            "channelsBelowTarget": {
                channel: {
                    "playable": coverage_counts.get(channel, 0),
                    "candidates": count,
                }
                for channel, count in channel_candidate_counts.items()
                if coverage_counts.get(channel, 0) < max_per_channel
            },
        } if kind == "television" else None,
        "videoFrameDecodePassedRoutes": verified_count if kind == "television" else None,
        "availableCount": verified_count,
        "pendingCount": sum(stream_url(row) in pending_urls for row in selected),
        "belowMinimum": verified_count < min_routes,
        "addedCount": sum((channel_key(row), stream_url(row)) not in previous_rows for row in selected),
        "retiredOrReplacedCount": len(set(previous_rows) - {
            (channel_key(row), stream_url(row)) for row in selected
        }),
        "outcome": "partial" if failed or pending_rows or verified_count < min_routes else "complete",
        "qualityLimits": {
            "continuousDecode": "sampled-only",
            "interpretation": (
                "only routes that passed the bounded video-frame decode are published; "
                "continuous playback is not guaranteed"
            ),
        } if kind == "television" else None,
        "verificationScope": "playable-video-frame-and-bounded-hls-quality"
            if kind == "television"
            else "transport-sample",
        "retainedLastGoodCandidates": len(previous_rows),
        "retiredOrReplacedPreviousRoutes": max(0, len(previous_rows) - previous_valid),
        "minimumRequired": min_routes,
        "maximumAllowed": max_routes,
        "maximumRoutesPerChannel": max_per_channel,
        "feedCount": len(urls),
        "failedFeeds": len(failed) + failed_children,
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }
    if kind == "television":
        status["quality"] = {url: TELEVISION_METRICS.get(url, {}) for url in verified_urls}
        status["routeDecisions"] = [
            {"channel": channel_key(row), "url": stream_url(row),
             "decision": "verified" if stream_url(row) in verified_urls else
                         "pending" if stream_url(row) in pending_urls else
                         "retired" if not retained_candidate(kind, stream_url(row), health) else "capacity-or-quality"}
            for row in candidates]
    if not verified_count:
        raise RuntimeError(
            f"{previous_name} has no successfully validated routes; "
            f"previousRoutes={len(previous_rows)}, previousAvailableRoutes={previous_valid}, "
            f"freshCandidates={status['freshCandidates']}, freshProbedRoutes={len(fresh_rows)}, "
            f"freshAvailableRoutes={status['freshAvailableRoutes']}, "
            f"freshProbeSkippedByBudget={status['freshProbeSkippedByBudget']}, "
            f"feedCount={len(urls)}, failedFeeds={len(failed) + failed_children}; keeping last-good"
        )
    if kind == "television" and verified_count < min_routes:
        status["coverageState"] = "below-minimum"
        status["outcome"] = "partial"
        log("television", "", f"Only {verified_count}/{min_routes} playable routes; "
            "expanded feed candidates and probe budget were exhausted")
    if kind == "television" and missing_required_channels:
        status["coverageState"] = "partial"
        status["outcome"] = "partial"
        log("television", "", "Publishing decoded routes; missing CCTV channels: "
            + ",".join(missing_required_channels))
    elif kind == "television":
        status["coverageState"] = "complete"
    output = ["#EXTM3U"]
    for row in selected:
        name, group, info, metadata = mark_probe_latency(
            row, probe_results.get(stream_url(row), (False, -1))[1]
        )
        name, group, info, metadata = mark_probe_state(
            (name, group, info, metadata), kind, "video-decoded" if kind == "television"
            else "sampled-readable", "short-video-quality" if kind == "television"
            else "transport-sample",
        )
        if kind == "television" and stream_url(row) not in pending_urls:
            is_cached = stream_url(row) in recent_urls and stream_url(row) not in TELEVISION_METRICS
            info = replace_extinf_attribute(
                info, "xmintv-probe-state",
                "recently-verified" if is_cached else "video-decoded",
            )
            info = replace_extinf_attribute(
                info, "xmintv-probe-scope",
                "health-cache" if is_cached else "short-video-quality",
            )
            metrics = TELEVISION_METRICS.get(stream_url(row), {})
            for key, value in metrics.items():
                if isinstance(value, (int, float, bool)):
                    info = replace_extinf_attribute(info, "xmintv-" + key.lower(), str(value).lower())
        if stream_url(row) in pending_urls:
            info = replace_extinf_attribute(info, "xmintv-probe-state", "pending")
            info = replace_extinf_attribute(info, "xmintv-probe-scope", "historical-unverified")
        # Ensure a source's group metadata is present without changing the rest of
        # its EXTINF attributes.
        if "group-title=" not in info:
            info = info.replace(",", f' group-title="{group}",', 1)
        output.append(info)
        output.extend(metadata)
    return stamp_playlist(output, status), status


def collect_vod(config, max_bytes, max_depth, child_limit, limits=None):
    if not config.get("ratingPolicy", {}).get("enabled"):
        return _collect_vod(config, max_bytes, max_depth, child_limit, limits)
    limits = limits or {}
    cap = int(limits.get("vodMaxSites", 500))
    adult_cap = min(cap, int(limits.get("vodAdultMaxSites", 50)))
    normal_min, adult_min = int(limits.get("vodMinSites", 100)), int(limits.get("vodAdultMinSites", 20))
    prior = []
    try:
        prior = read_json(catalog_bytes("vod.json")).get("sites", [])
    except Exception:
        pass
    combined, reports, failures = [], {}, {}
    for label in ("noadult", "adult"):
        token = ACTIVE_RATING.set(label)
        try:
            part_limits = dict(limits)
            if label == "adult":
                part_limits.update(vodMaxSites=adult_cap, vodMinSites=adult_min)
            result, reports[label] = _collect_vod(config, max_bytes, max_depth, child_limit, part_limits)
            combined.extend(result["sites"])
        except Exception as error:
            failures[label] = f"{type(error).__name__}: {error}"
            for site in prior:
                if site_rating(site) == label and retained_candidate(
                        "vod", source_key(site) + "\n" + str(site.get("api", ""))):
                    item = dict(site)
                    item.update(contentRating=label, xmintvUpdaterState="pending")
                    combined.append(item)
        finally:
            ACTIVE_RATING.reset(token)
    if not reports:
        raise RuntimeError(f"Both VOD rating groups failed; keeping previous: {failures}")
    combined = allocate(combined, site_rating, cap, adult_cap,
                        lambda item: (source_key(item), item.get("api")))
    rating_counts = counts(combined, site_rating,
        lambda item: item.get("xmintvUpdaterState") == "available",
        normal_min, adult_min, adult_cap)
    report = dict(reports.get("noadult", {}))
    report.update(updatedAt=dt.datetime.now(dt.timezone.utc).isoformat(),
                  availableCount=rating_counts["noadult"]["available"],
                  sourceCount=len(combined), ratingCounts=rating_counts,
                  ratingErrors=failures,
                  belowMinimum=rating_counts["noadult"]["belowMinimum"],
                  outcome="partial" if failures or any(rating_counts[label]["belowMinimum"]
                            for label in ("noadult", "adult")) else "complete")
    return {"spider": "", "sites": combined, "lives": [], "parses": [],
            "ratingSchema": 1}, report


def collect_playlists(urls, max_bytes, child_limit, previous_name,
                      max_routes=PLAYLIST_MAX_ROUTES, min_routes=PLAYLIST_MIN_ROUTES,
                      max_per_channel=MAX_ROUTES_PER_CHANNEL, max_probe_routes=MAX_PROBE_ROUTES,
                      kind="", live_profile_pattern=""):
    if not RATING_POLICY:
        return _collect_playlists(urls, max_bytes, child_limit, previous_name,
            max_routes, min_routes, max_per_channel, max_probe_routes, kind, live_profile_pattern)
    adult_cap = min(max_routes, int(RATING_POLICY.get(kind + "AdultMaxRoutes", 500)))
    adult_min = int(RATING_POLICY.get(kind + "AdultMinRoutes", 100))
    prior = []
    try:
        prior = (television_baseline(previous_name) if kind == "television" else
                 parse_playlist(catalog_bytes(previous_name).decode("utf-8"), "last-good", True))
    except Exception:
        pass
    combined, reports, failures = [], {}, {}
    for label in ("noadult", "adult"):
        token = ACTIVE_RATING.set(label)
        try:
            lines, reports[label] = _collect_playlists(
                urls, max_bytes, child_limit, previous_name,
                adult_cap if label == "adult" else max_routes,
                adult_min if label == "adult" else min_routes,
                max_per_channel, max_probe_routes, kind, live_profile_pattern)
            combined.extend(parse_playlist("\n".join(lines), "last-good", True))
        except Exception as error:
            failures[label] = f"{type(error).__name__}: {error}"
            for row in prior:
                if kind != "television" and row_rating(row) == label and retained_candidate(
                        kind, stream_url(row)):
                    info = replace_extinf_attribute(row[2], "xmintv-probe-state", "pending")
                    info = replace_extinf_attribute(info, "xmintv-probe-scope", "historical-unverified")
                    combined.append((row[0], row[1], info, row[3]))
        finally:
            ACTIVE_RATING.reset(token)
    if not reports:
        raise RuntimeError(f"Both {kind} rating groups failed; keeping previous: {failures}")
    combined = allocate(combined, row_rating, max_routes, adult_cap,
                        lambda row: (channel_key(row), stream_url(row)))
    channel_counts, bounded = {}, []
    for row in combined:
        key = channel_key(row)
        if channel_counts.get(key, 0) >= max_per_channel:
            continue
        channel_counts[key] = channel_counts.get(key, 0) + 1
        bounded.append(row)
    combined = bounded
    rating_counts = counts(combined, row_rating,
        lambda row: 'xmintv-probe-state="pending"' not in row[2], min_routes, adult_min, adult_cap)
    report = dict(reports.get("noadult", {}))
    report.update(updatedAt=dt.datetime.now(dt.timezone.utc).isoformat(),
                  availableCount=rating_counts["noadult"]["available"],
                  channelRoutes=len(combined), ratingCounts=rating_counts, ratingErrors=failures,
                  ratingReports=reports, channels=len(channel_counts),
                  pendingCount=sum(entry["pending"] for entry in rating_counts.values()),
                  belowMinimum=rating_counts["noadult"]["belowMinimum"],
                  outcome="partial" if failures or any(rating_counts[label]["belowMinimum"]
                            for label in ("noadult", "adult")) else "complete")
    if kind == "television":
        report["videoFrameDecodePassedRoutes"] = sum(entry["available"] for entry in rating_counts.values())
        report["verificationScope"] = "playable-video-frame-and-bounded-hls-quality"
        report["qualityLimits"] = {
            "continuousDecode": "sampled-only",
            "interpretation": (
                "only routes that passed the bounded video-frame decode are published; "
                "continuous playback is not guaranteed"
            ),
        }
        report.setdefault("requiredChannelCoverage", {"missing": []})
    output = ["#EXTM3U"]
    for _, _, info, metadata in combined:
        output.extend([info, *metadata])
    return stamp_playlist(output, report), report


def atomic_write(path: Path, data: bytes) -> None:
    validate_output(path.name, data)
    if path.name in catalog_crypto.NAMES:
        data = catalog_crypto.encode(data, path.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.name in ("vod.json", "television.m3u", "live.m3u") and path.is_file():
        try:
            old = path.read_bytes()
            validate_output(path.name, old)
        except (OSError, ValueError):
            old = None
        if old is not None:
            old = catalog_crypto.encode(old, path.name)
            backup = path.with_name(path.name + ".previous")
            backup_temp = backup.with_suffix(backup.suffix + ".tmp")
            backup_temp.write_bytes(old)
            os.replace(backup_temp, backup)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_bytes(data)
    os.replace(temp, path)


def validate_output(name: str, data: bytes) -> None:
    if name in catalog_crypto.NAMES:
        data = catalog_crypto.decode(data, name)
    if not data.strip():
        raise ValueError(f"{name}: refusing empty output")
    if name == "vod.json":
        obj = read_json(data)
        token = ACTIVE_RATING.set("validation")
        try:
            if not isinstance(obj, dict) or not any(eligible_site(site) for site in obj.get("sites", [])):
                raise ValueError("vod.json: refusing empty catalog")
        finally:
            ACTIVE_RATING.reset(token)
    elif name in ("television.m3u", "live.m3u"):
        if not parse_playlist(data.decode("utf-8-sig"), name, True):
            raise ValueError(f"{name}: refusing empty playlist")


def recover_outputs() -> None:
    for name in ("vod.json", "television.m3u", "live.m3u"):
        path = OUTPUT / name
        try:
            raw = path.read_bytes()
            validate_output(name, raw)
            if os.environ.get("MINTV_ENCRYPT_CATALOGS", "false").lower() == "true":
                backup = path.with_name(name + ".previous")
                if b'"mintv-catalog"' not in raw[:256] or (
                        backup.is_file() and b'"mintv-catalog"' not in backup.read_bytes()[:256]):
                    try:
                        atomic_write(path, raw)
                    except Exception as error:
                        raise RuntimeError("Encryption migration failed; keeping current catalog") from error
            continue
        except (OSError, ValueError):
            pass
        try:
            data = path.with_name(name + ".previous").read_bytes()
            validate_output(name, data)
            atomic_write(path, data)
        except (OSError, ValueError):
            # An uninitialized catalog stays absent; never create an empty file.
            if path.is_file() and b'"mintv-catalog"' not in path.read_bytes()[:256]:
                os.replace(path, path.with_name(name + ".invalid"))


def refresh_reason(previous: dict, kind: str, minimum: int, now: dt.datetime,
                   scheduled: bool, catalog_present: bool = True) -> str:
    if not scheduled:
        return "manual-or-code-update"
    result = previous.get("results", {}).get(kind, {})
    attempt = previous.get("attempts", {}).get(kind, {})
    count = result.get("availableCount", result.get("respondingApis", result.get("channelRoutes", 0)))
    low = not catalog_present or count < minimum or bool((result.get("requiredChannelCoverage") or {}).get("missing"))
    low = low or any(value.get("belowMinimum", False)
                     for key, value in result.get("ratingCounts", {}).items() if key in ("noadult", "adult"))
    failures = int(attempt.get("failures", 0))
    interval = min(6, 2 ** min(failures, 3)) if low or failures else 24
    try:
        at = dt.datetime.fromisoformat(attempt.get("at") or result["updatedAt"])
        if (now - at).total_seconds() < interval * 3600:
            return ""
    except (KeyError, ValueError, TypeError):
        return "initialize"
    return "below-minimum" if low else "retry" if failures else "scheduled"


def publish(name: str, value: object) -> None:
    data = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if not data.strip():
        raise ValueError(f"{name} empty")
    atomic_write(OUTPUT / name, data)


def main() -> int:
    global RATING_POLICY, FEED_RATINGS
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    RATING_POLICY = config.get("limits", {}) if config.get("ratingPolicy", {}).get("enabled") else None
    FEED_RATINGS = dict(config.get("ratingPolicy", {}).get("feedRatings", {}))
    television_only = os.environ.get("MINTV_UPDATE_ONLY") == "television"
    recover_outputs()
    try:
        previous_report = read_json((OUTPUT / "status.json").read_bytes())
    except Exception:
        previous_report = {}
    max_bytes = int(config.get("maxBytes", 4 * 1024 * 1024))
    depth = int(config.get("maxCatalogDepth", 2))
    children = int(config.get("maxCatalogChildren", 24))
    limits = config.get("limits", {}) if isinstance(config.get("limits"), dict) else {}
    vod_max = max(1, min(500, int(limits.get("vodMaxSites", VOD_MAX_SITES))))
    vod_min = max(1, min(vod_max, int(limits.get("vodMinSites", VOD_MIN_SITES))))
    tv_max = max(1, min(3000, int(limits.get("televisionMaxRoutes", PLAYLIST_MAX_ROUTES))))
    tv_min = max(1, min(tv_max, int(limits.get("televisionMinRoutes", PLAYLIST_MIN_ROUTES))))
    live_max = max(1, min(3000, int(limits.get("liveMaxRoutes", PLAYLIST_MAX_ROUTES))))
    live_min = max(1, min(live_max, int(limits.get("liveMinRoutes", PLAYLIST_MIN_ROUTES))))
    per_channel = max(1, min(5, int(limits.get("maxRoutesPerChannel", MAX_ROUTES_PER_CHANNEL))))
    max_probe_routes = max(1, min(MAX_PROBE_ROUTES, int(limits.get("maxProbeRoutes", MAX_PROBE_ROUTES))))
    results = dict(previous_report.get("results", {}))
    errors = dict(previous_report.get("errors", {}))
    attempts = dict(previous_report.get("attempts", {}))
    current_results = {}
    now = dt.datetime.now(dt.timezone.utc)
    scheduled = os.environ.get("MINTV_SCHEDULED") == "true"
    reasons = {kind: refresh_reason(previous_report, kind, floor, now, scheduled,
                                   (OUTPUT / ("vod.json" if kind == "vod" else kind + ".m3u")).is_file())
               for kind, floor in (("vod", vod_min), ("television", tv_min), ("live", live_min))}
    if not television_only and reasons["vod"]:
        try:
            vod, status = collect_vod(config, max_bytes, depth, children, limits)
            publish("vod.json", vod)
            results["vod"] = status
            current_results["vod"] = status
            errors.pop("vod", None)
        except Exception as error:
            errors["vod"] = f"{type(error).__name__}: {error}"
            log("vod", "", errors["vod"])
    playlist_policy = (
        ("television.m3u", "televisionFeeds", tv_max, tv_min, "television"),
        ("live.m3u", "liveFeeds", live_max, live_min, "live"),
    )
    live_profile_pattern = str(config.get("liveProfilePattern", ""))
    for name, field, route_limit, route_floor, kind in playlist_policy:
        if television_only and kind != "television":
            continue
        if not reasons[kind]:
            continue
        try:
            feeds = [str(url) for url in config.get(field, []) if isinstance(url, str)]
            playlist, status = collect_playlists(
                feeds, max_bytes, children, name, route_limit, route_floor,
                per_channel, max_probe_routes, kind,
                live_profile_pattern if kind == "live" else "",
            )
            atomic_write(OUTPUT / name, ("\n".join(playlist) + "\n").encode("utf-8"))
            results[name.removesuffix(".m3u")] = status
            current_results[kind] = status
            errors.pop(kind, None)
        except Exception as error:
            errors[name.removesuffix(".m3u")] = f"{type(error).__name__}: {error}"
            log(name, "", errors[name.removesuffix(".m3u")])
            # Validation failure must never mutate the last-good snapshot. In
            # particular, do not publish a partial category-filtered migration.
    # Persist health transitions even if every category failed its publication
    # floor; last-good catalogs remain untouched in that case.
    try:
        health = read_health_state()
        publish("health-state.json", health)
    except Exception as error:
        log("health", "", f"state save failed: {type(error).__name__}: {error}")
    for kind in ("television",) if television_only else ("vod", "television", "live"):
        if not reasons[kind]:
            continue
        attempts[kind] = {
            "at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "startedAt": now.isoformat(), "trigger": reasons[kind],
            "failures": 0 if kind in current_results else int(attempts.get(kind, {}).get("failures", 0)) + 1,
            "outcome": current_results.get(kind, {}).get("outcome", "failed-kept-previous"),
        }
    report = {
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "results": results,
        "errors": errors,
        "attempts": attempts,
    }
    publish("status.json", report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not current_results and any(reasons.values()):
        required = ("vod.json", "television.m3u", "live.m3u")
        try:
            for name in required:
                validate_output(name, (OUTPUT / name).read_bytes())
        except (OSError, ValueError):
            print("All source groups failed and no complete last-good set exists.", file=sys.stderr)
            return 1
        print("All groups kept their last-good snapshots; health and failure status were updated.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
