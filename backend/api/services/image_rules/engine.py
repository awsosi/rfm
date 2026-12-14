"""
Image rule engine: pure functions from ExifTool tags and rules to results.

Nothing here touches files, the network or the database.

``tags`` is one file's ``exiftool -j -n -G1`` object (``"PNG:BitDepth": 8``).
A rule ends in one of four states for a file:

- ``pass``
- ``fail``: the file breaks the rule; counts with the rule's ``severity``
- ``missing``: the tag the rule needs is absent; counts per ``on_missing``
- ``skip``: the rule does not apply (disabled, other format, scope, exception)

A custom rule describes the problem: it fails when ALL its conditions hold.
"""

import fnmatch
import re
from typing import Any, Iterable, Optional

from .defaults import builtin_rules

SEVERITIES = ("block", "warn", "info")
ON_MISSING = ("skip", "warn", "block")
SCOPES = ("push", "replace", "both")
OPERATORS = ("=", "!=", "<", "<=", ">", ">=", "in", "not in", "regex", "exists", "not exists")
PLACEHOLDERS = ("file", "folder", "rule", "value", "expected")
MAX_REGEX_LENGTH = 200
MAX_RULES = 200

# Real file type (ExifTool) or extension -> format name used in rules
_FORMATS = {"jpeg": "jpg", "jpg": "jpg", "jpe": "jpg", "tiff": "tif", "tif": "tif",
            "png": "png", "gif": "gif", "bmp": "bmp", "webp": "webp"}
# APNG and friends are still PNG files; Extended WEBP is WebP
_TYPE_PREFIXES = {"extended webp": "webp", "apng": "png"}

_SIZE_GROUP = {"png": "PNG", "jpg": "File", "tif": "IFD0", "gif": "GIF", "bmp": "File"}

_COLOR_NAMES = {"rgb": "RGB", "gray": "skala szarości", "palette": "paleta (indeksowany)", "cmyk": "CMYK", "lab": "Lab"}
_PHOTOSHOP_MODES = {0: "bitmapa", 1: "skala szarości", 2: "indeksowany", 3: "RGB", 4: "CMYK",
                    7: "wielokanałowy", 8: "bichromia", 9: "Lab"}
_TAG_RE = re.compile(r"[A-Za-z0-9_-]+:[A-Za-z0-9_-]+")
_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


class RuleConfigError(ValueError):
    """The rule definitions cannot be used; ``errors`` are Polish sentences."""

    def __init__(self, errors: list):
        self.errors = errors
        super().__init__("; ".join(errors))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def normalise_format(value: Any) -> Optional[str]:
    text = str(value or "").strip().lower().lstrip(".")
    return _TYPE_PREFIXES.get(text) or _FORMATS.get(text)


def file_format(tags: dict, name: str = "") -> str:
    """Format by real content; the extension only when ExifTool found no type."""
    return (normalise_format(tags.get("File:FileType"))
            or str(tags.get("File:FileType") or "").lower()
            or normalise_format(name.rpartition(".")[2]) or "")


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(str(value).strip().replace(",", "."))
    except ValueError:
        return None
    return number if number == number and abs(number) != float("inf") else None


def _fmt(value: Any) -> str:
    number = _number(value)
    if number is not None and number == int(number):
        return str(int(number))
    return str(value).strip()


def _true(value: Any) -> bool:
    return value is True or str(value).strip().lower() in ("true", "1", "yes")


def _range_text(low, high, unit="") -> str:
    unit = f" {unit}" if unit else ""
    if low is not None and high is not None:
        return f"{_fmt(low)}{unit}" if low == high else f"{_fmt(low)}–{_fmt(high)}{unit}"
    if low is not None:
        return f"co najmniej {_fmt(low)}{unit}"
    if high is not None:
        return f"najwyżej {_fmt(high)}{unit}"
    return "dowolne"


def is_exempt(folder: str, patterns: Iterable[str]) -> bool:
    """Folder name against globs, or a regex written as ``re:<pattern>``."""
    for pattern in patterns or []:
        if pattern.startswith("re:"):
            if re.search(pattern[3:], folder, re.IGNORECASE):
                return True
        elif fnmatch.fnmatchcase(folder.casefold(), pattern.casefold()):
            return True
    return False


def render_message(template: str, values: dict) -> str:
    # Not str.format: the template is user input
    return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m.group(1), m.group(0))), template)


# ---------------------------------------------------------------------------
# Built-in checks: (tags, params, name) -> (state, value, expected)
# ---------------------------------------------------------------------------

def _dimensions(tags, p, name):
    fmt = file_format(tags, name)
    group = _SIZE_GROUP.get(fmt)
    groups = [group] if group else ["RIFF", "File"]
    width = height = None
    for g in groups:
        width, height = _number(tags.get(f"{g}:ImageWidth")), _number(tags.get(f"{g}:ImageHeight"))
        if width is not None and height is not None:
            break
    mode, tolerance = p["mode"], p["tolerance"]
    prefix = {"exact": "", "min": "co najmniej ", "max": "najwyżej "}[mode]
    expected = f"{prefix}{p['width']}×{p['height']} px" + (f" (±{tolerance})" if tolerance else "")
    if width is None or height is None:
        return "missing", None, expected

    def fits(actual, wanted):
        if mode == "min":
            return actual >= wanted - tolerance
        if mode == "max":
            return actual <= wanted + tolerance
        return abs(actual - wanted) <= tolerance

    ok = fits(width, p["width"]) and fits(height, p["height"])
    return ("pass" if ok else "fail"), f"{int(width)}×{int(height)}", expected


def _xy(tags, group, factor):
    """(x, y) in dpi; a missing Y is taken as X. None without a resolution."""
    x, y = _number(tags.get(f"{group}:XResolution")), _number(tags.get(f"{group}:YResolution"))
    if x is None:
        return None
    return x * factor, (x if y is None else y) * factor


def _exif_dpi(tags, group):
    # EXIF/TIFF ResolutionUnit: 1 none, 2 inch (also the default), 3 cm
    unit = _number(tags.get(f"{group}:ResolutionUnit"))
    if unit == 1:
        return None
    return _xy(tags, group, 2.54 if unit == 3 else 1.0)


def dpi_sources(tags: dict, name: str = "") -> dict:
    """Every DPI the file carries: ``container``, ``exif``, ``xmp`` -> (x, y)."""
    found = {}
    fmt = file_format(tags, name)
    if fmt == "png":
        x, y = _number(tags.get("PNG-pHYs:PixelsPerUnitX")), _number(tags.get("PNG-pHYs:PixelsPerUnitY"))
        if x is not None and _number(tags.get("PNG-pHYs:PixelUnits")) == 1:  # pixels per metre
            found["container"] = (x * 0.0254, (x if y is None else y) * 0.0254)
    elif fmt == "jpg":
        # JFIF ResolutionUnit: 0 is only an aspect ratio, 1 inch, 2 cm
        unit = _number(tags.get("JFIF:ResolutionUnit"))
        if unit in (1, 2) and _xy(tags, "JFIF", 1) is not None:
            found["container"] = _xy(tags, "JFIF", 2.54 if unit == 2 else 1.0)
    elif fmt == "tif" and _exif_dpi(tags, "IFD0") is not None:
        found["container"] = _exif_dpi(tags, "IFD0")
    for source, group in (("exif", "IFD0"), ("xmp", "XMP-tiff")):
        if _exif_dpi(tags, group) is not None:
            found[source] = _exif_dpi(tags, group)
    return found


def _dpi(tags, p, name):
    low, high, precision = p["min"], p["max"], p["precision"]
    expected = _range_text(low, high, "dpi")
    sources = dpi_sources(tags, name)
    wanted = p["source"]
    used = sources if wanted in ("any", "all_must_match") else {k: v for k, v in sources.items() if k == wanted}
    if not used:
        return "missing", None, expected

    def fits(pair):
        # 72 dpi is stored as 2835 px/m = 72.009 dpi: round before comparing
        return all(low <= round(v, precision) <= high for v in pair)

    def text(pair):
        x, y = (_fmt(round(v, max(precision, 0))) for v in pair)
        return x if x == y else f"{x}×{y}"

    verdicts = [fits(pair) for pair in used.values()]
    ok = any(verdicts) if wanted == "any" else all(verdicts)
    value = text(next(iter(used.values()))) if len(used) == 1 else ", ".join(
        f"{source} {text(pair)}" for source, pair in used.items())
    return ("pass" if ok else "fail"), value, expected


def color_mode(tags: dict, name: str = "") -> Optional[tuple]:
    """(type, has alpha, [bit depths]) or None when the file does not say."""
    fmt = file_format(tags, name)
    if fmt == "png":
        kind = {0: ("gray", False), 2: ("rgb", False), 3: ("palette", False), 4: ("gray", True),
                6: ("rgb", True)}.get(_number(tags.get("PNG:ColorType")))
        bits = tags.get("PNG:BitDepth")
    elif fmt == "jpg":
        kind = {1: ("gray", False), 3: ("rgb", False), 4: ("cmyk", False)}.get(_number(tags.get("File:ColorComponents")))
        bits = tags.get("File:BitsPerSample")
    elif fmt == "tif":
        photometric = _number(tags.get("IFD0:PhotometricInterpretation"))
        # Photometric -> (type, channels without alpha); 6 is YCbCr, i.e. RGB content
        base = {0: ("gray", 1), 1: ("gray", 1), 2: ("rgb", 3), 3: ("palette", 1), 5: ("cmyk", 4),
                6: ("rgb", 3), 8: ("lab", 3)}.get(photometric)
        samples = _number(tags.get("IFD0:SamplesPerPixel")) or (base[1] if base else 0)
        kind = (base[0], samples > base[1]) if base else None
        bits = tags.get("IFD0:BitsPerSample")
    else:
        return None
    if kind is None:
        return None
    depths = sorted({int(v) for v in re.findall(r"\d+", str(bits if bits is not None else ""))})
    return kind[0], kind[1], depths


def _color_mode(tags, p, name):
    types, depths_allowed = p["allowed_types"], p["allowed_bit_depths"]
    names = [_COLOR_NAMES.get(t, t) for t in types]
    expected = " lub ".join(names)
    if not p["alpha_allowed"]:
        expected += " bez kanału alfa"
    if depths_allowed:
        expected += f", {'/'.join(str(d) for d in depths_allowed)} bit"
    mode = color_mode(tags, name)
    if mode is None:
        return "missing", None, expected
    kind, alpha, depths = mode
    value = _COLOR_NAMES.get(kind, kind) + ("+alfa" if alpha else "")
    if depths:
        value += f", {'/'.join(str(d) for d in depths)} bit"
    ok = (kind in types and (p["alpha_allowed"] or not alpha)
          and (not depths_allowed or not depths or all(d in depths_allowed for d in depths)))
    return ("pass" if ok else "fail"), value, expected


def _icc_profile(tags, p, name):
    expected = " lub ".join(p["descriptions"])
    description = tags.get("ICC_Profile:ProfileDescription")
    space = str(tags.get("ICC-header:ColorSpaceData") or "").strip()
    if description is None and not space:
        return "missing", None, expected
    text = str(description or "").strip()

    def matches(wanted):
        if p["match"] == "contains":
            return wanted.casefold() in text.casefold()
        if p["match"] == "regex":
            return re.search(wanted, text) is not None
        return text == wanted.strip()

    ok = any(matches(w) for w in p["descriptions"])
    value = text or "bez nazwy"
    if p["require_rgb"] and space and space != "RGB":
        ok = False
        value += f" (przestrzeń {space})"
    return ("pass" if ok else "fail"), value, expected


def _photoshop_mode(tags, p, name):
    def label(code):
        return f"{code} ({_PHOTOSHOP_MODES[code]})" if code in _PHOTOSHOP_MODES else str(code)

    expected = " lub ".join(label(code) for code in p["allowed"])
    mode = _number(tags.get("XMP-photoshop:ColorMode"))
    if mode is None:
        return "missing", None, expected
    return ("pass" if mode in p["allowed"] else "fail"), label(int(mode)), expected


def _desaturation(tags, p, name):
    problems, seen = [], False
    expected = "zdjęcie kolorowe"

    saturation = _number(tags.get("XMP-crs:Saturation"))
    if saturation is not None and p["saturation_threshold"] is not None:
        seen = True
        if saturation <= p["saturation_threshold"]:
            problems.append(f"Saturation {_fmt(saturation)}")
    grayscale = tags.get("XMP-crs:ConvertToGrayscale")
    if grayscale is not None and p["check_grayscale"]:
        seen = True
        if _true(grayscale):
            problems.append("ConvertToGrayscale")
    vibrance = _number(tags.get("XMP-crs:Vibrance"))
    if vibrance is not None and p["vibrance_threshold"] is not None:
        seen = True
        if vibrance <= p["vibrance_threshold"]:
            problems.append(f"Vibrance {_fmt(vibrance)}")
    if p["hsl_threshold"] is not None:
        prefix = "XMP-crs:SaturationAdjustment"
        hsl = {k[len(prefix):]: _number(v) for k, v in tags.items() if k.startswith(prefix)}
        hsl = {k: v for k, v in hsl.items() if v is not None}
        if hsl:
            seen = True
            low = [k for k, v in hsl.items() if v <= p["hsl_threshold"]]
            # One muted colour is normal retouching; all of them is a grey photo
            if low and (p["hsl_mode"] == "any" or len(low) == len(hsl)):
                problems.append("nasycenie HSL: " + ", ".join(sorted(low)))

    if problems:
        return "fail", ", ".join(problems), expected
    return ("pass" if seen else "missing"), None, expected


def _format_consistency(tags, p, name):
    extension = name.rpartition(".")[2].lower()
    expected = extension.upper()
    real = tags.get("File:FileType")
    if not real:
        return "missing", None, expected
    ok = normalise_format(extension) is not None and normalise_format(extension) == normalise_format(real)
    return ("pass" if ok else "fail"), str(real), expected


def _file_size(tags, p, name):
    expected = _range_text(p["min_kb"], p["max_kb"], "kB")
    size = _number(tags.get("System:FileSize"))
    if size is None:
        return "missing", None, expected
    kb = size / 1024
    ok = (p["min_kb"] is None or kb >= p["min_kb"]) and (p["max_kb"] is None or kb <= p["max_kb"])
    return ("pass" if ok else "fail"), str(round(kb)), expected


# ---------------------------------------------------------------------------
# Custom rules
# ---------------------------------------------------------------------------

def _as_list(value) -> list:
    if isinstance(value, list):
        return value
    return [part.strip() for part in str(value).split(",") if part.strip()]


def _equal(actual, wanted) -> bool:
    a, b = _number(actual), _number(wanted)
    if a is not None and b is not None:
        return a == b
    if isinstance(actual, bool) or isinstance(wanted, bool):
        return str(actual).lower() == str(wanted).strip().lower()
    return str(actual).strip() == str(wanted).strip()


def condition_holds(actual: Any, operator: str, wanted: Any) -> bool:
    if operator == "=":
        return _equal(actual, wanted)
    if operator == "!=":
        return not _equal(actual, wanted)
    if operator == "in":
        return any(_equal(actual, item) for item in _as_list(wanted))
    if operator == "not in":
        return not any(_equal(actual, item) for item in _as_list(wanted))
    if operator == "regex":
        return re.search(wanted, str(actual)[:2000]) is not None
    a, b = _number(actual), _number(wanted)
    if a is None or b is None:
        return False
    return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[operator]


def _condition_text(c) -> str:
    if c["op"] in ("exists", "not exists"):
        return f"{c['tag']} {'istnieje' if c['op'] == 'exists' else 'nie istnieje'}"
    wanted = ", ".join(str(v) for v in _as_list(c["value"])) if c["op"] in ("in", "not in") else c["value"]
    return f"{c['tag']} {c['op']} {wanted}"


def _custom(tags, p, name):
    conditions = p["conditions"]
    expected = "nie: " + " i ".join(_condition_text(c) for c in conditions)
    missing, holds = [], True
    for c in conditions:
        actual = tags.get(c["tag"])
        if c["op"] in ("exists", "not exists"):
            holds = holds and ((actual is not None) == (c["op"] == "exists"))
        elif actual is None:
            missing.append(c["tag"])
        else:
            holds = holds and condition_holds(actual, c["op"], c["value"])
    value = ", ".join(f"{c['tag']}={_fmt(tags[c['tag']])[:200]}" for c in conditions if c["tag"] in tags) or "brak tagu"
    if not holds:
        return "pass", value, expected  # one condition is false whatever the missing tags hold
    if missing:
        return "missing", "brak tagu " + ", ".join(missing), expected
    return "fail", value, expected


_CHECKS = {
    "dimensions": _dimensions,
    "dpi": _dpi,
    "color_mode": _color_mode,
    "icc_profile": _icc_profile,
    "photoshop_mode": _photoshop_mode,
    "desaturation": _desaturation,
    "format_consistency": _format_consistency,
    "file_size": _file_size,
    "custom": _custom,
}


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

def _result(rule, file, state, severity, value, expected, message):
    return {
        "file": file, "rule_id": rule["id"], "rule": rule["name"], "state": state,
        "severity": severity, "value": value, "expected": expected, "message": message,
    }


def evaluate_file(rules: list, folder: str, name: str, tags: Optional[dict], scope: Optional[str],
                  error: Optional[str] = None) -> list:
    """
    Every rule's result for one file, passes and skips included.

    ``scope`` None tests a file outside any flow, so the scope is not applied.
    A file whose metadata could not be read is blocked: nothing is proven.
    """
    if tags is None:
        rule = {"id": "metadata", "name": "Odczyt metadanych"}
        return [_result(rule, name, "fail", "block", None, None,
                        f"{name}: nie można odczytać metadanych ({error or 'nieznany błąd'})")]
    fmt = file_format(tags, name)
    results = []
    for rule in rules:
        skip = None
        if not rule["enabled"]:
            skip = "reguła wyłączona"
        elif scope and rule["scope"] not in ("both", scope):
            skip = "reguła nie dotyczy tej operacji"
        elif rule["formats"] and fmt not in rule["formats"]:
            skip = f"reguła nie dotyczy formatu {fmt or '?'}"
        elif is_exempt(folder, rule["exceptions"]):
            skip = "folder jest na liście wyjątków"
        if skip:
            results.append(_result(rule, name, "skip", None, None, None, skip))
            continue

        state, value, expected = _CHECKS[rule["kind"]](tags, rule["params"], name)
        severity = message = None
        if state == "fail":
            severity = rule["severity"]
        elif state == "missing" and rule["on_missing"] != "skip":
            severity = rule["on_missing"]
        if state in ("fail", "missing"):
            shown = value if value is not None else "brak danych"
            message = render_message(rule["message"], {
                "file": name, "folder": folder, "rule": rule["name"], "value": shown, "expected": expected,
            })
        results.append(_result(rule, name, state, severity, value, expected, message))
    return results


def evaluate_folder(config: dict, folder: str, files: list, scope: str) -> dict:
    """
    Judge a folder. ``files``: ``{"name", "tags", "error"}`` per photo.

    Returns ``{"status": ok|info|warn|block, "results": [...]}`` with only the
    results that carry a severity.
    """
    results = []
    for item in files:
        results += [
            r for r in evaluate_file(config["rules"], folder, item["name"], item.get("tags"), scope, item.get("error"))
            if r["severity"]
        ]
    found = {r["severity"] for r in results}
    status = next((s for s in SEVERITIES if s in found), "ok")
    return {"status": status, "results": results}


def warning_keys(results: list) -> set:
    """What a user accepts when confirming warnings."""
    return {(r["file"], r["rule_id"], r["message"]) for r in results if r["severity"] == "warn"}


# ---------------------------------------------------------------------------
# Definition checks
# ---------------------------------------------------------------------------

def _check_regex(pattern, where, errors):
    if not isinstance(pattern, str) or not pattern:
        errors.append(f"{where}: puste wyrażenie regularne")
    elif len(pattern) > MAX_REGEX_LENGTH:
        errors.append(f"{where}: wyrażenie regularne jest dłuższe niż {MAX_REGEX_LENGTH} znaków")
    else:
        try:
            re.compile(pattern)
        except re.error as exc:
            errors.append(f"{where}: niepoprawne wyrażenie regularne „{pattern}” ({exc})")


def _check_number(params, key, where, errors, *, optional=False, minimum=None, integer=False):
    value = params.get(key)
    if value is None and optional:
        params[key] = None
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        errors.append(f"{where}: „{key}” musi być liczbą")
    elif integer and value != int(value):
        errors.append(f"{where}: „{key}” musi być liczbą całkowitą")
    elif minimum is not None and value < minimum:
        errors.append(f"{where}: „{key}” nie może być mniejsze niż {minimum}")
    elif integer:
        params[key] = int(value)


def _check_choice(value, allowed, label, where, errors):
    if value not in allowed:
        errors.append(f"{where}: niedozwolona wartość „{value}” pola „{label}”")


def _check_params(kind, p, where, errors):
    if kind == "dimensions":
        for key in ("width", "height"):
            _check_number(p, key, where, errors, minimum=1, integer=True)
        _check_number(p, "tolerance", where, errors, minimum=0, integer=True)
        _check_choice(p.get("mode"), ("exact", "min", "max"), "mode", where, errors)
    elif kind == "dpi":
        before = len(errors)
        for key in ("min", "max"):
            _check_number(p, key, where, errors, minimum=0)
        if len(errors) == before and p["min"] > p["max"]:
            errors.append(f"{where}: minimum jest większe niż maksimum")
        _check_number(p, "precision", where, errors, minimum=0, integer=True)
        _check_choice(p.get("source"), ("container", "exif", "xmp", "any", "all_must_match"), "source", where, errors)
    elif kind == "color_mode":
        types = p.get("allowed_types")
        if not isinstance(types, list) or not types or any(t not in _COLOR_NAMES for t in types):
            errors.append(f"{where}: wybierz co najmniej jeden dozwolony tryb koloru")
        depths = p.get("allowed_bit_depths")
        if not isinstance(depths, list) or any(d not in (1, 2, 4, 8, 16, 32) for d in depths):
            errors.append(f"{where}: dozwolone głębie to 1, 2, 4, 8, 16, 32")
        p["alpha_allowed"] = bool(p.get("alpha_allowed"))
    elif kind == "icc_profile":
        wanted = p.get("descriptions")
        if not isinstance(wanted, list) or not wanted or any(not isinstance(d, str) or not d.strip() for d in wanted):
            errors.append(f"{where}: podaj co najmniej jedną nazwę profilu")
        elif p.get("match") == "regex":
            for d in wanted:
                _check_regex(d, where, errors)
        _check_choice(p.get("match"), ("exact", "contains", "regex"), "match", where, errors)
        p["require_rgb"] = bool(p.get("require_rgb"))
    elif kind == "photoshop_mode":
        allowed = p.get("allowed")
        if not isinstance(allowed, list) or not allowed or any(a not in _PHOTOSHOP_MODES for a in allowed):
            errors.append(f"{where}: dozwolone tryby to {', '.join(map(str, _PHOTOSHOP_MODES))}")
    elif kind == "desaturation":
        for key in ("saturation_threshold", "vibrance_threshold", "hsl_threshold"):
            _check_number(p, key, where, errors, optional=True)
        p["check_grayscale"] = bool(p.get("check_grayscale"))
        _check_choice(p.get("hsl_mode"), ("all", "any"), "hsl_mode", where, errors)
    elif kind == "file_size":
        before = len(errors)
        for key in ("min_kb", "max_kb"):
            _check_number(p, key, where, errors, optional=True, minimum=0)
        if len(errors) == before and None not in (p["min_kb"], p["max_kb"]) and p["min_kb"] > p["max_kb"]:
            errors.append(f"{where}: minimum jest większe niż maksimum")
    elif kind == "custom":
        conditions = p.get("conditions")
        if not isinstance(conditions, list) or not conditions:
            errors.append(f"{where}: dodaj co najmniej jeden warunek")
            return
        for index, c in enumerate(conditions, 1):
            at = f"{where}, warunek {index}"
            if not isinstance(c, dict):
                errors.append(f"{at}: niepoprawny format")
                continue
            tag, op, value = c.get("tag"), c.get("op"), c.get("value")
            if not isinstance(tag, str) or not _TAG_RE.fullmatch(tag.strip()):
                errors.append(f"{at}: tag musi mieć postać Grupa:Nazwa, np. XMP-crs:Saturation")
            else:
                c["tag"] = tag.strip()
            if op not in OPERATORS:
                errors.append(f"{at}: nieznany operator „{op}”")
                continue
            if op in ("exists", "not exists"):
                c["value"] = None
            elif value is None or value == "" or value == []:
                errors.append(f"{at}: podaj wartość")
            elif op in ("<", "<=", ">", ">=") and _number(value) is None:
                errors.append(f"{at}: operator {op} wymaga liczby")
            elif op == "regex":
                _check_regex(value, at, errors)
            elif op in ("in", "not in") and not _as_list(value):
                errors.append(f"{at}: podaj listę wartości")


def check_config(config: Any) -> dict:
    """
    Validate rule definitions and return them normalised.

    Raises ``RuleConfigError`` with every problem found. Built-in rules are
    required (editable, not deletable) and keep their kind.
    """
    if not isinstance(config, dict) or not isinstance(config.get("rules"), list):
        raise RuleConfigError(["Niepoprawny format konfiguracji reguł"])
    if len(config["rules"]) > MAX_RULES:
        raise RuleConfigError([f"Za dużo reguł (najwyżej {MAX_RULES})"])

    builtin = {rule["id"]: rule for rule in builtin_rules()}
    errors, rules, seen = [], [], set()
    for index, raw in enumerate(config["rules"], 1):
        if not isinstance(raw, dict):
            errors.append(f"Reguła {index}: niepoprawny format")
            continue
        rule_id = str(raw.get("id") or "").strip()
        name = str(raw.get("name") or "").strip()
        where = f"Reguła „{name or rule_id or index}”"
        if not _ID_RE.fullmatch(rule_id):
            errors.append(f"{where}: identyfikator może zawierać małe litery, cyfry, „-” i „_”")
        if rule_id in seen:
            errors.append(f"{where}: identyfikator „{rule_id}” jest użyty dwa razy")
        seen.add(rule_id)
        if not name:
            errors.append(f"{where}: podaj nazwę")

        base = builtin.get(rule_id)
        rule = {
            "id": rule_id,
            "kind": rule_id if base else "custom",
            "builtin": base is not None,
            "name": name[:200],
            "enabled": bool(raw.get("enabled")),
            "severity": raw.get("severity"),
            "scope": raw.get("scope"),
            "on_missing": raw.get("on_missing"),
            "message": str(raw.get("message") or "").strip(),
        }
        _check_choice(rule["severity"], SEVERITIES, "severity", where, errors)
        _check_choice(rule["scope"], SCOPES, "scope", where, errors)
        _check_choice(rule["on_missing"], ON_MISSING, "on_missing", where, errors)
        if not rule["message"] or len(rule["message"]) > 500:
            errors.append(f"{where}: podaj komunikat (najwyżej 500 znaków)")
        unknown = [p for p in re.findall(r"\{(\w+)\}", rule["message"]) if p not in PLACEHOLDERS]
        if unknown:
            errors.append(f"{where}: nieznane pola w komunikacie: {', '.join(unknown)}")

        formats = raw.get("formats")
        known = [normalise_format(f) for f in formats] if isinstance(formats, list) else [None]
        if None in known:
            errors.append(f"{where}: dozwolone formaty to {', '.join(sorted(set(_FORMATS.values())))}")
        rule["formats"] = sorted({f for f in known if f})

        exceptions = raw.get("exceptions")
        if not isinstance(exceptions, list) or any(not isinstance(e, str) for e in exceptions):
            errors.append(f"{where}: wyjątki muszą być listą wzorców")
            exceptions = []
        rule["exceptions"] = [e.strip() for e in exceptions if e.strip()]
        for pattern in rule["exceptions"]:
            if pattern.startswith("re:"):
                _check_regex(pattern[3:], f"{where}, wyjątek", errors)

        params = raw.get("params") if isinstance(raw.get("params"), dict) else {}
        # Unknown parameters are dropped, absent ones take their default
        allowed = base["params"] if base else {"conditions": []}
        rule["params"] = {key: params.get(key, default) for key, default in allowed.items()}
        if not base:
            rule["params"]["conditions"] = [
                {"tag": c.get("tag"), "op": c.get("op"), "value": c.get("value")} if isinstance(c, dict) else c
                for c in (params.get("conditions") or [])
            ]
        _check_params(rule["kind"], rule["params"], where, errors)
        rules.append(rule)

    for rule_id, rule in builtin.items():
        if rule_id not in seen:
            errors.append(f"Brakuje wbudowanej reguły „{rule['name']}” – można ją wyłączyć, ale nie usunąć")
    if errors:
        raise RuleConfigError(errors)
    return {"rules": rules}


def diff_configs(old: Optional[dict], new: dict) -> list:
    """Changes between two configurations, one entry per changed field."""
    before = {r["id"]: r for r in (old or {}).get("rules", [])}
    after = {r["id"]: r for r in new["rules"]}
    changes = []
    for rule_id, rule in after.items():
        if rule_id not in before:
            changes.append({"rule_id": rule_id, "rule": rule["name"], "change": "added"})
            continue
        for key, value in rule.items():
            previous = before[rule_id].get(key)
            if key == "params":
                for name in sorted(set(value) | set(previous or {})):
                    a, b = (previous or {}).get(name), value.get(name)
                    if a != b:
                        changes.append({"rule_id": rule_id, "rule": rule["name"], "change": "changed",
                                        "field": f"params.{name}", "old": a, "new": b})
            elif previous != value:
                changes.append({"rule_id": rule_id, "rule": rule["name"], "change": "changed",
                                "field": key, "old": previous, "new": value})
    for rule_id, rule in before.items():
        if rule_id not in after:
            changes.append({"rule_id": rule_id, "rule": rule["name"], "change": "removed"})
    return changes
