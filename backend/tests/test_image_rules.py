"""
The image rules on generated photos, with the tags ExifTool really returns.

With the worker's C# code (see sandbox_worker.py) the last test also proves that
a photo's non-pixel bytes alone give the same metadata as the complete file.
"""

import base64
import copy
import os
import shutil
from types import SimpleNamespace

import pytest

from api.config import get_settings
from api.schemas import WorkerRequest
from api.services.image_rules import engine, metadata
from api.services.image_rules.defaults import builtin_rules, default_config
from tests.photo_fixtures import make_photo, valid_photo
from tests.sandbox_worker import WORKER_ADDR, SandboxWorkerService

pytestmark = pytest.mark.skipif(not shutil.which("exiftool"), reason="ExifTool not installed")


def rule(rule_id, **params):
    """A configuration whose only enabled rule is ``rule_id``."""
    rules = builtin_rules()
    for item in rules:
        item["enabled"] = item["id"] == rule_id
        if item["id"] == rule_id:
            item["params"].update(params)
    return engine.check_config({"rules": rules})


def custom(conditions, **changes):
    return {"id": "moja-regula", "name": "Moja reguła", "enabled": True, "severity": "block", "scope": "both",
            "on_missing": "skip", "message": "{file}: {value}", "formats": [], "exceptions": [],
            "params": {"conditions": conditions}, **changes}


async def judge(photo, config=None, folder="KURTKA 1", scope="push"):
    """{rule id: severity} of what the rules say, and the whole outcome."""
    tags = (await metadata.run_exiftool(photo.parent))[photo.name]
    outcome = engine.evaluate_folder(config or default_config(), folder, [{"name": photo.name, "tags": tags}], scope)
    return {r["rule_id"]: r["severity"] for r in outcome["results"]}, outcome


async def test_valid_photo_passes_although_xmp_says_300_dpi(tmp_path):
    photo = valid_photo(tmp_path / "1.png")
    found, outcome = await judge(photo)
    assert found == {} and outcome["status"] == "ok"

    # 72 dpi is stored as 2835 pixels per metre; only a strict source sees the 300
    found, outcome = await judge(photo, rule("dpi", source="all_must_match"))
    assert found == {"dpi": "block"}
    assert outcome["results"][0]["message"] == "1.png: rozdzielczość container 72, xmp 300 dpi, wymagane 70–72 dpi"
    assert (await judge(photo, rule("dpi", source="xmp")))[0] == {"dpi": "block"}
    assert (await judge(photo, rule("dpi", source="any")))[0] == {}


async def test_valid_jpeg_and_tiff_pass(tmp_path):
    for name in ("a.jpg", "b.tif"):
        assert (await judge(valid_photo(tmp_path / name[0] / name)))[0] == {}


async def test_gray_photo(tmp_path):
    photo = make_photo(tmp_path / "1.png", mode="LA", icc="Gray Gamma 2.2", tags=["-XMP-photoshop:ColorMode=1"])
    found, outcome = await judge(photo)
    assert found == {"color_mode": "block", "icc_profile": "block", "photoshop_mode": "block"}
    messages = {r["rule_id"]: r["message"] for r in outcome["results"]}
    assert messages["color_mode"] == "1.png: tryb koloru skala szarości+alfa, 8 bit, wymagany RGB, 8 bit"
    assert messages["photoshop_mode"] == "1.png: tryb Photoshop 1 (skala szarości), wymagany 3 (RGB)"


@pytest.mark.parametrize("tags, blocked", [
    (["-XMP-crs:Saturation=-100"], True),
    (["-XMP-crs:ConvertToGrayscale=True"], True),
    (["-XMP-crs:Saturation=-40", "-XMP-crs:ConvertToGrayscale=False", "-XMP-crs:Vibrance=-100"], False),
    ([], False),
])
async def test_desaturation(tmp_path, tags, blocked):
    found, _ = await judge(make_photo(tmp_path / "1.png", mode="RGBA", tags=tags))
    assert found == ({"desaturation": "block"} if blocked else {})


async def test_hsl_desaturation_needs_every_colour_by_default(tmp_path):
    one = make_photo(tmp_path / "a" / "1.jpg", tags=["-XMP-crs:SaturationAdjustmentRed=-100",
                                                     "-XMP-crs:SaturationAdjustmentBlue=0"])
    assert (await judge(one, rule("desaturation", hsl_threshold=-100)))[0] == {}
    assert (await judge(one, rule("desaturation", hsl_threshold=-100, hsl_mode="any")))[0] == {"desaturation": "block"}


@pytest.mark.parametrize("name, options, expected", [
    ("1.png", {"size": (2000, 2999)}, {"dimensions": "block"}),
    ("1.png", {"dpi": 300}, {"dpi": "block"}),
    ("1.png", {"dpi": None}, {"dpi": "warn"}),
    ("1.png", {"icc": "Adobe RGB (1998)"}, {"icc_profile": "block"}),
    ("1.png", {"icc": None}, {"icc_profile": "warn"}),
    ("1.jpg", {"mode": "CMYK", "icc": "Coated FOGRA39"}, {"color_mode": "block", "icc_profile": "block"}),
    ("1.png", {"file_format": "JPEG"}, {"format_consistency": "block"}),
    ("1.tif", {"mode": "RGBA"}, {}),
])
async def test_single_defects(tmp_path, name, options, expected):
    assert (await judge(make_photo(tmp_path / name, **options)))[0] == expected


async def test_dimension_modes_and_tolerance(tmp_path):
    photo = make_photo(tmp_path / "1.jpg", size=(2002, 3100))
    assert (await judge(photo, rule("dimensions", tolerance=2)))[0] == {"dimensions": "block"}
    assert (await judge(photo, rule("dimensions", mode="min")))[0] == {}
    assert (await judge(photo, rule("dimensions", mode="max")))[0] == {"dimensions": "block"}
    assert (await judge(photo, rule("dimensions", tolerance=100)))[0] == {}


async def test_file_size_rule_is_off_by_default(tmp_path):
    photo = make_photo(tmp_path / "1.jpg")
    assert (await judge(photo, rule("file_size", min_kb=100_000)))[0] == {"file_size": "warn"}
    assert (await judge(photo))[0] == {}


async def test_scope_exceptions_and_formats(tmp_path):
    photo = make_photo(tmp_path / "1.png", size=(100, 100))
    config = default_config()
    size_rule = config["rules"][0]
    size_rule["exceptions"] = ["SKARPETY*", r"re:^PASEK \d+$"]
    assert (await judge(photo, config))[0] == {"dimensions": "block"}
    assert (await judge(photo, config, folder="skarpety 12"))[0] == {}
    assert (await judge(photo, config, folder="PASEK 77"))[0] == {}
    size_rule["scope"] = "replace"
    assert (await judge(photo, config))[0] == {}
    assert (await judge(photo, config, scope="replace"))[0] == {"dimensions": "block"}
    size_rule.update(scope="both", formats=["jpg"])
    assert (await judge(photo, config))[0] == {}


async def test_custom_rules(tmp_path):
    photo = make_photo(tmp_path / "1.jpg", tags=["-XMP-crs:Contrast2012=30", "-IFD0:Software=Adobe Photoshop 25.1"])

    async def fires(*conditions, **changes):
        config = engine.check_config({"rules": rule("dimensions")["rules"][1:] + [builtin_rules()[0] | {"enabled": False}]
                                      + [custom(list(conditions), **changes)]})
        return (await judge(photo, config))[0].get("moja-regula")

    contrast, software = "XMP-crs:Contrast2012", "IFD0:Software"
    for op, value, hit in [("=", "30", True), ("!=", 30, False), ("<", 30, False), ("<=", 30, True), (">", 29, True),
                           (">=", 31, False), ("in", "10, 30", True), ("not in", [10, 30], False),
                           ("exists", None, True), ("not exists", None, False)]:
        assert (await fires({"tag": contrast, "op": op, "value": value})) == ("block" if hit else None), op
    assert await fires({"tag": software, "op": "regex", "value": r"Photoshop 2\d"}) == "block"
    # All conditions must hold
    assert await fires({"tag": contrast, "op": ">", "value": 10}, {"tag": software, "op": "=", "value": "GIMP"}) is None
    # Missing tag
    absent = {"tag": "XMP-crs:Exposure2012", "op": ">", "value": 1}
    assert await fires(absent) is None
    assert await fires(absent, on_missing="warn") == "warn"


def test_definitions_are_checked():
    # Saving untouched defaults must not show up as a change
    assert engine.check_config(default_config()) == default_config()
    config = default_config()
    config["rules"][0]["params"]["mode"] = "about"
    config["rules"][1]["params"]["min"] = 100
    config["rules"][2]["message"] = "{plik} zły"
    config["rules"][3]["exceptions"] = ["re:("]
    config["rules"].pop(5)
    config["rules"] += [custom([{"tag": "Saturation", "op": "=", "value": 1}]),
                        custom([{"tag": "XMP-crs:Saturation", "op": "<", "value": "dużo"},
                                {"tag": "XMP-crs:Saturation", "op": "like", "value": 1}])]
    with pytest.raises(engine.RuleConfigError) as exc:
        engine.check_config(config)
    text = "\n".join(exc.value.errors)
    for part in ("„mode”", "minimum jest większe", "plik", "niepoprawne wyrażenie", "„Odbarwienie (Camera Raw)”",
                 "Grupa:Nazwa", "użyty dwa razy", "wymaga liczby", "nieznany operator „like”"):
        assert part in text, part


def test_message_placeholders_are_replaced_literally():
    text = engine.render_message("{file} {value} {other} {0.__class__}", {"file": "a{value}.jpg", "value": 1})
    assert text == "a{value}.jpg 1 {other} {0.__class__}"


def test_diff_names_every_change():
    old, new = default_config(), copy.deepcopy(default_config())
    new["rules"][1]["params"]["max"] = 300
    new["rules"][0]["enabled"] = False
    new["rules"].append(custom([]))
    assert engine.diff_configs(old, new) == [
        {"rule_id": "dimensions", "rule": "Wymiary", "change": "changed", "field": "enabled", "old": True, "new": False},
        {"rule_id": "dpi", "rule": "Rozdzielczość (DPI)", "change": "changed", "field": "params.max", "old": 72, "new": 300},
        {"rule_id": "moja-regula", "rule": "Moja reguła", "change": "added"},
    ]


async def test_unreadable_metadata_blocks():
    outcome = engine.evaluate_folder(default_config(), "X", [{"name": "1.jpg", "tags": None, "error": "brak"}], "push")
    assert outcome["status"] == "block"
    assert outcome["results"][0]["message"] == "1.jpg: nie można odczytać metadanych (brak)"


async def test_photos_rebuilt_from_headers_have_the_same_metadata(tmp_path):
    """Through the worker's read_headers: same tags as the complete file, few bytes sent."""
    worker = SandboxWorkerService(get_settings(), os.getenv("TEST_SANDBOX") or tmp_path)
    folder = worker.path("A:/HEADERS")
    xmp = ["-XMP-crs:Saturation=-20", "-XMP-tiff:XResolution=300", "-XMP-photoshop:ColorMode=3", "-ExifIFD:ISO=200"]
    photos = [
        make_photo(folder / "1.png", mode="RGBA", tags=xmp),
        make_photo(folder / "2.jpg", tags=xmp, quality=95),
        make_photo(folder / "3.jpg", tags=xmp, progressive=True),
        make_photo(folder / "4.tif", tags=xmp),
        make_photo(folder / "5.tif", mode="CMYK", icc="Coated FOGRA39"),
        make_photo(folder / "6.tif", tags=xmp, compression="tiff_lzw"),
        make_photo(folder / "7.webp", tags=xmp, size=(400, 600)),
        make_photo(folder / "8.png", file_format="JPEG"),
        make_photo(folder / "ą ę, ś.jpg", tags=xmp),
        make_photo(folder / "9.gif", mode="L", icc=None, size=(400, 600)),
        make_photo(folder / "10.bmp", icc=None, size=(400, 600)),
    ]
    expected = await metadata.run_exiftool(folder)
    names = [p.name for p in photos]

    class Db:
        async def execute(self, *a): ...
        async def commit(self): ...

    read = await metadata.read_folder_metadata(SimpleNamespace(), "A:/HEADERS", names, worker, Db())

    assert [f["name"] for f in read] == names
    for item in read:
        assert item["error"] is None
        assert item["tags"] == expected[item["name"]], item["name"]

    if WORKER_ADDR:
        response = await worker.send_command(None, WorkerRequest(
            command="read_headers", source_path="A:/HEADERS", params={"files": names}), None)
        for item in response.error_details["error_details"]["files"]:
            sent = sum(len(base64.b64decode(data)) for _, data in item["ranges"])
            assert sent < 40_000, (item["name"], sent, item["size"])


def test_rebuild_refuses_data_outside_the_file(tmp_path):
    with pytest.raises(ValueError):
        metadata.rebuild_file(tmp_path / "x", 10, [[8, "AAAAAAAA"]])
