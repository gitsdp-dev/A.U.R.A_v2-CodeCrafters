from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from actions import open_app as open_app_mod
from core.app_registry import (
    InstalledApp,
    _deduplicate,
    launch_installed_app,
    resolve_installed_app,
    search_installed_apps,
)


def _sample_catalog() -> list[InstalledApp]:
    return [
        InstalledApp(
            name="Audacity",
            launch_target=r"F:\Audacity\Audacity.exe",
            kind="exe",
            source="startapps",
            process_hint="audacity",
        ),
        InstalledApp(
            name="Adobe Photoshop 2026",
            launch_target=r"E:\Photoshop Files\Adobe Photoshop 2026\Photoshop.exe",
            kind="exe",
            source="startapps",
            process_hint="photoshop",
        ),
        InstalledApp(
            name="Visual Studio Code",
            launch_target=r"C:\Users\demo\AppData\Local\Programs\Microsoft VS Code\Code.exe",
            kind="exe",
            source="app_paths",
            process_hint="code",
        ),
        InstalledApp(
            name="Calculator",
            launch_target="Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
            kind="aumid",
            source="startapps",
            process_hint="calculator",
        ),
        InstalledApp(
            name="Uninstall Audacity",
            launch_target=r"F:\Audacity\unins000.exe",
            kind="exe",
            source="start_menu",
            process_hint="unins000",
        ),
        InstalledApp(
            name="7-Zip Help",
            launch_target=r"C:\Program Files\7-Zip\7-zip.chm",
            kind="lnk",
            source="start_menu",
            process_hint="7zip",
        ),
        InstalledApp(
            name="7-Zip 25.01 (x64)",
            launch_target=r"C:\Program Files\7-Zip\7zFM.exe",
            kind="exe",
            source="uninstall",
            process_hint="7zfm",
        ),
    ]


def test_resolves_apps_across_drives_aliases_and_versions():
    catalog = _sample_catalog()

    assert resolve_installed_app("audacity", apps=catalog).launch_target == r"F:\Audacity\Audacity.exe"
    assert resolve_installed_app("photoshop", apps=catalog).name == "Adobe Photoshop 2026"
    assert resolve_installed_app("vscode", apps=catalog).name == "Visual Studio Code"
    assert resolve_installed_app("calc", apps=catalog).kind == "aumid"
    assert resolve_installed_app("7-zip", apps=catalog).name == "7-Zip 25.01 (x64)"
    assert resolve_installed_app("nonexistent_app_99999", apps=catalog) is None


def test_noise_entries_are_excluded_from_normal_search():
    catalog = _sample_catalog()
    names = [a.name for a in search_installed_apps("", apps=catalog)]

    assert "Uninstall Audacity" not in names
    assert "7-Zip Help" not in names
    assert "Audacity" in names


def test_deduplicate_prefers_direct_exe_over_shortcut():
    items = [
        InstalledApp("Audacity", r"C:\menu\Audacity.lnk", "lnk", "start_menu"),
        InstalledApp("Audacity", r"F:\Audacity\Audacity.exe", "exe", "startapps"),
    ]
    result = _deduplicate(items)
    assert len(result) == 1
    assert result[0].kind == "exe"


def test_normalize_does_not_collide_short_aliases():
    assert open_app_mod._normalize("Excel Viewer Pro") != "x"
    assert open_app_mod._normalize("ExactCalc") == "ExactCalc"
    assert open_app_mod._normalize("vscode") == "code"


def test_launch_installed_app_uses_safe_popen_and_shell_appsfolder():
    exe_app = InstalledApp("Audacity", r"F:\Audacity\Audacity.exe", "exe", "startapps")
    uwp_app = InstalledApp("Calculator", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App", "aumid", "startapps")
    bad_app = InstalledApp("Evil", "calc.exe; whoami", "exe", "startapps")

    with (
        patch("core.app_registry._SYSTEM", "Windows"),
        patch("core.app_registry.subprocess.Popen") as popen,
    ):
        ok_exe, _ = launch_installed_app(exe_app)
        assert ok_exe is True
        assert popen.call_args_list[0].args[0] == [r"F:\Audacity\Audacity.exe"]
        assert popen.call_args_list[0].kwargs["shell"] is False

        ok_uwp, _ = launch_installed_app(uwp_app)
        assert ok_uwp is True
        assert popen.call_args_list[1].args[0] == [
            "explorer.exe",
            r"shell:AppsFolder\Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
        ]
        assert popen.call_args_list[1].kwargs["shell"] is False

        ok_bad, _ = launch_installed_app(bad_app)
        assert ok_bad is False


def test_list_installed_apps_tool_and_action_loader_discovery():
    from core.action_loader import discover_actions

    registry = discover_actions(Path("actions"), logger=lambda _m: None)
    assert registry.has("open_app")
    assert registry.has("list_installed_apps")

    catalog = _sample_catalog()
    with patch("core.app_registry.get_installed_apps", return_value=catalog):
        found = open_app_mod.list_installed_apps({"query": "photoshop"})
        missing = open_app_mod.list_installed_apps({"query": "nonexistent_app_99999"})

    assert "Adobe Photoshop 2026" in found
    assert "No installed app matching" in missing


def test_open_app_windows_uses_registry_and_focuses_running_window():
    match = InstalledApp("Audacity", r"F:\Audacity\Audacity.exe", "exe", "startapps", process_hint="audacity")
    with (
        patch("core.app_registry.resolve_installed_app", return_value=match),
        patch("core.app_registry.find_running_window_for_app", return_value=12345),
        patch("actions.open_app._focus_hwnd_windows", return_value=True) as focus_fn,
        patch("core.app_registry.launch_installed_app") as launch_fn,
    ):
        ok = open_app_mod._launch_windows("Audacity")

    assert ok is True
    focus_fn.assert_called_once_with(12345)
    launch_fn.assert_not_called()


def test_start_menu_result_classifier_accepts_apps_and_rejects_web_or_docs():
    from core.app_registry import _is_software_start_result

    assert _is_software_start_result("Audacity\nApp", "audacity") > 1.0
    assert _is_software_start_result("Best match, Photoshop, Desktop app", "photoshop") > 1.0
    assert _is_software_start_result("Search the web for audacity", "audacity") == 0.0
    assert _is_software_start_result("See web results", "audacity") == 0.0
    assert _is_software_start_result("Audacity notes.pdf, Document", "audacity") == 0.0
    assert _is_software_start_result("Get Audacity from Microsoft Store", "audacity") == 0.0
    assert _is_software_start_result("No results found", "audacity") == 0.0
    assert _is_software_start_result("Uninstall Audacity, App", "audacity") == 0.0


def test_start_menu_search_fallback_opens_matching_software_and_dismisses_on_miss():
    from types import SimpleNamespace
    from core import app_registry

    invoked: list[str] = []

    class _FakeInvoke:
        def Invoke(self):
            invoked.append("ok")

    fake_ctrl = SimpleNamespace(iface_invoke=_FakeInvoke())
    keys: list[str] = []

    with (
        patch("core.app_registry._SYSTEM", "Windows"),
        patch("pyautogui.press", side_effect=lambda k: keys.append(k)),
        patch("pyautogui.write"),
        patch("pyautogui.hotkey"),
        patch("time.sleep"),
        patch("core.app_registry._find_start_menu_software_item", return_value=fake_ctrl),
    ):
        ok, msg = app_registry.start_menu_search_fallback("MyCustomApp", poll_timeout=1.0)

    assert ok is True
    assert invoked == ["ok"]
    assert "Start Menu" in msg
    assert "win" in keys
    assert "escape" not in keys

    keys.clear()
    with (
        patch("core.app_registry._SYSTEM", "Windows"),
        patch("pyautogui.press", side_effect=lambda k: keys.append(k)),
        patch("pyautogui.write"),
        patch("pyautogui.hotkey"),
        patch("time.sleep"),
        patch("core.app_registry._find_start_menu_software_item", return_value=None),
    ):
        ok_miss, msg_miss = app_registry.start_menu_search_fallback("GhostApp999", poll_timeout=0.8)

    assert ok_miss is False
    assert "No matching software" in msg_miss
    assert "win" in keys
    assert "escape" in keys


def test_open_app_windows_falls_back_to_start_menu_when_registry_misses():
    with (
        patch("core.app_registry.resolve_installed_app", return_value=None),
        patch("actions.open_app.shutil.which", return_value=None),
        patch(
            "core.app_registry.start_menu_search_fallback",
            return_value=(True, "Opened 'CustomApp' via Start Menu search."),
        ) as fallback,
    ):
        assert open_app_mod._launch_windows("CustomApp") is True
        fallback.assert_called_once_with("CustomApp")

    with (
        patch("core.app_registry.resolve_installed_app", return_value=None),
        patch("actions.open_app.shutil.which", return_value=None),
        patch(
            "core.app_registry.start_menu_search_fallback",
            return_value=(False, "No matching software found."),
        ) as fallback_miss,
    ):
        assert open_app_mod._launch_windows("MissingApp") is False
        fallback_miss.assert_called_once_with("MissingApp")
