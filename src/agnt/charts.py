"""Console chart rendering for agnt stats — sparklines, bar charts, trends."""

import math

BLOCKS = " ▁▂▃▄▅▆▇█"


def sparkline(values: list[float], width: int = 40, label: str = "") -> str:
    """Render a Unicode sparkline from a list of values."""
    if not values:
        return f"{label:>20}  (no data)"

    mn = min(values)
    mx = max(values)
    rng = mx - mn if mx != mn else 1

    # Resample to fit width
    if len(values) > width:
        chunk = len(values) / width
        resampled = []
        for i in range(width):
            start = int(i * chunk)
            end = int((i + 1) * chunk)
            if start >= len(values):
                break
            resampled.append(sum(values[start:end]) / max(1, end - start))
        values = resampled
        mn = min(values)
        mx = max(values)
        rng = mx - mn if mx != mn else 1

    chars = []
    for v in values:
        idx = min(7, max(0, int((v - mn) / rng * 7)))
        chars.append(BLOCKS[idx])

    return f"{label:>20}  {''.join(chars)}  {mn:.0f}-{mx:.0f}"


def bar_chart(items: list[tuple[str, float]], width: int = 30, label: str = "") -> str:
    """Render a horizontal bar chart from labeled values."""
    if not items:
        return f"{label:>20}  (no data)"

    max_val = max(v for _, v in items) if items else 1
    max_label = max(len(k) for k, _ in items) if items else 0

    lines = []
    if label:
        lines.append(f"  {label}")
    for key, val in items:
        bar_len = int(val / max_val * width) if max_val else 0
        bar = "█" * bar_len
        lines.append(f"    {key:<{max_label}}  {bar} {val:.0f}")
    return "\n".join(lines)


def trend_arrow(current: float, previous: float) -> str:
    """Return a trend indicator arrow."""
    if previous == 0:
        return "→"
    pct = (current - previous) / previous * 100
    if pct > 10:
        return "↑↑"
    elif pct > 2:
        return "↑"
    elif pct < -10:
        return "↓↓"
    elif pct < -2:
        return "↓"
    return "→"


def distribution_viz(values: list[float], bins: int = 10, label: str = "") -> str:
    """Render a mini distribution histogram."""
    if not values:
        return ""

    mn = min(values)
    mx = max(values)
    if mx == mn:
        return f"  {label}: all {mn:.0f}"

    bin_width = (mx - mn) / bins
    counts = [0] * bins
    for v in values:
        idx = min(bins - 1, int((v - mn) / bin_width))
        counts[idx] += 1

    max_count = max(counts) if counts else 1
    bar_width = 20

    lines = [f"  {label} distribution:"]
    for i, c in enumerate(counts):
        lo = mn + i * bin_width
        bar_len = int(c / max_count * bar_width) if max_count else 0
        bar = "█" * bar_len
        lines.append(f"    {lo:>8.0f}-{lo + bin_width:<8.0f}  {bar} {c}")

    return "\n".join(lines)
