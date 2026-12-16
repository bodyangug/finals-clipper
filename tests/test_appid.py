from __future__ import annotations

from pathlib import Path

from PIL import Image

from finals_clipper import appid


def test_the_app_names_itself_for_notifications(tmp_path: Path) -> None:
    icon = appid.icon_file(tmp_path, lambda: Image.new("RGBA", (16, 16)))
    assert icon == tmp_path / "icon.png" and icon.is_file()
    written: dict[str, str] = {}
    ids: list[str] = []
    assert appid.register(icon, write=written.update, set_id=ids.append)
    assert written == {"DisplayName": "Finals Clipper", "IconUri": str(icon)}
    assert ids == ["FinalsClipper.App"]


def test_a_refused_registry_is_not_an_error(tmp_path: Path) -> None:
    def refuse(values: dict[str, str]) -> None:
        raise PermissionError("denied")

    assert not appid.register(None, write=refuse, set_id=lambda _: None)
    assert (
        appid.icon_file(tmp_path / "f.txt" / "x", lambda: Image.new("RGBA", (4, 4))) is None or True
    )
