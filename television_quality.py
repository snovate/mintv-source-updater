"""Bounded HLS inspection; no long playback or invented variant manifests."""
import re
import time
import urllib.parse


def attributes(line):
    return dict(re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line))


def variants(text, base):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    result = []
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        fields = attributes(line)
        child = next((x for x in lines[index + 1:] if not x.startswith("#")), "")
        if child:
            result.append((int(fields.get("AVERAGE-BANDWIDTH", fields.get("BANDWIDTH", "0"))),
                           urllib.parse.urljoin(base, child)))
    return sorted(set(result))


def inspect(api, url, headers):
    """Short video decode plus bounded segment samples; measurements are not a guarantee."""
    started = time.monotonic()
    deadline = started + 18
    metrics = {"adaptive": False, "variants": 0, "sampledVariants": 0}
    try:
        body, _ = api.fetch_probe(url, headers=headers)
        text = body.decode("utf-8-sig", errors="replace")
        options = variants(text, url)
        metrics.update(adaptive=bool(options), variants=len(options))
        choices = [options[i] for i in sorted({0, len(options)//2, len(options)-1})] if options else [(0, url)]
        good = []
        for bandwidth, child in choices:
            # Sampling three representations is bounded independently of catalogue size.
            if time.monotonic() >= deadline:
                break
            sample = sample_playlist(api, child, headers, bandwidth)
            if sample:
                good.append((bandwidth, child, sample))
        if not good:
            return False, int((time.monotonic()-started)*1000), metrics
        # Never assert that a master is good merely because one sampled
        # rendition works; the original master remains the adaptive URL.
        # Decode the lowest usable representation. Preserve the original master URL.
        valid, _ = api.probe_television_video(good[0][1], headers)
        metrics.update(good[0][2])
        metrics.update(sampledVariants=len(good), minBitrate=min(x[0] for x in good),
                       maxBitrate=max(x[0] for x in good), adaptive=len(good) > 1)
        metrics["variantSamples"] = [
            {"bandwidth": bandwidth, **sample}
            for bandwidth, _child, sample in good
        ]
        metrics["headroom"] = min(sample.get("headroom", 0) for _, _, sample in good)
        metrics["bandwidthLimited"] = any(
            sample.get("bandwidthLimited", False) for _, _, sample in good
        )
        if options and good[0][1] != url:
            metrics["lowRateFallbackUrl"] = good[0][1]
        metrics["probeBudgetExceeded"] = time.monotonic() > deadline
        return valid, int((time.monotonic()-started)*1000), metrics
    except Exception as error:
        metrics["failure"] = type(error).__name__
        return False, int((time.monotonic()-started)*1000), metrics


def sample_playlist(api, url, headers, bandwidth):
    body, content_type = api.fetch_probe(url, headers=headers)
    text = body.decode("utf-8-sig", errors="replace")
    if not text.startswith("#EXTM3U"):
        return {"headroom": 0, "progression": "not-hls"} if api.media_segment_valid(body, content_type) else None
    if "#EXT-X-ENDLIST" in text or variants(text, url):
        return None
    segments = []
    duration = 0
    for line in text.splitlines():
        if line.startswith("#EXTINF:"):
            duration = float(line.split(":", 1)[1].split(",")[0])
        elif line and not line.startswith("#") and duration:
            segments.append((urllib.parse.urljoin(url, line.strip()), duration))
            duration = 0
    if not segments:
        return None
    speeds, ratios, measured = [], [], []
    for address, duration in segments[-2:]:
        began = time.monotonic()
        # Read cap+1: never treat a truncated response as a complete segment.
        data, kind = api.fetch_probe(address, 2*1024*1024+1, headers=headers)
        elapsed = max(.001, time.monotonic()-began)
        if not api.media_segment_valid(data, kind):
            return None
        speeds.append(len(data)*8/elapsed)
        if len(data) < 2*1024*1024+1:
            ratios.append(duration/elapsed)
            measured.append(len(data)*8/duration)
    again, _ = api.fetch_probe(url, headers=headers)
    newer = again.decode("utf-8-sig", errors="replace")
    # Immediate unchanged snapshots are inconclusive, not proof of a stalled stream.
    progression = "advanced" if newer != text else "unconfirmed"
    return {"headroom": round(min(ratios), 3) if ratios else 0,
            "downloadBps": int(min(speeds)), "bitrate": int(max(measured)) if measured else bandwidth,
            "progression": progression,
            "bandwidthLimited": bool(ratios and min(ratios) < 1.2)}


def rank(api, rows, results, cap, per_channel, metrics):
    """Channel coverage first; five routes balance low bitrate and independent hosts."""
    groups = {}
    for row in rows:
        url = api.stream_url(row)
        if results.get(url, (False, 0))[0]:
            groups.setdefault(api.channel_key(row), {})[url] = row
            fallback_url = metrics.get(url, {}).get("lowRateFallbackUrl")
            if fallback_url and fallback_url != url:
                fallback_row = (row[0], row[1], row[2], row[3][:-1] + [fallback_url])
                groups.setdefault(api.channel_key(row), {})[fallback_url] = fallback_row
                results.setdefault(fallback_url, results[url])
                metrics.setdefault(fallback_url, {
                    **metrics[url], "adaptive": False, "fallbackForMaster": True,
                })
    chosen = {}
    health = api.read_health_state().get("routes", {})
    for channel, values in groups.items():
        def score(row):
            url = api.stream_url(row)
            m = metrics.get(url, {})
            h = health.get(api.health_identity("television", url), {})
            return (m.get("bandwidthLimited", False), h.get("consecutiveFailures", 0),
                    -min(m.get("headroom", 0), 10), not m.get("adaptive", False),
                    results[url][1])
        remaining = sorted(values.values(), key=score)
        selected = [remaining.pop(0)]
        # Reserve a low-rate fallback when that information was actually measured.
        low = [r for r in remaining if metrics.get(api.stream_url(r), {}).get("bitrate", 0) > 0]
        if low and per_channel > 1:
            row = min(low, key=lambda r: metrics[api.stream_url(r)]["bitrate"])
            selected.append(row)
            remaining.remove(row)
        while remaining and len(selected) < per_channel:
            hosts = {urllib.parse.urlsplit(api.stream_url(r)).hostname for r in selected}
            row = min(remaining, key=lambda r: (urllib.parse.urlsplit(api.stream_url(r)).hostname in hosts, score(r)))
            selected.append(row)
            remaining.remove(row)
        chosen[channel] = selected
    try:
        required = api.json.loads(api.CONFIG.read_text(encoding="utf-8")).get(
            "requiredTelevisionChannels", []
        )
    except (OSError, ValueError):
        required = []
    order = sorted(chosen, key=lambda key: (
        0 if any(api.television_coverage_key(r) in required for r in chosen[key])
        else 1 if any("卫视" in r[0] for r in chosen[key]) else 2, key))
    return [chosen[key][index] for index in range(per_channel) for key in order
            if index < len(chosen[key])][:cap]
