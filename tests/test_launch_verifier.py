from modules.desktop import launch_verifier as lv


def _run(before, after_steps, names, timeout=3.0):
    steps = iter(after_steps)
    last = {}

    def snap():
        nonlocal last
        try:
            last = next(steps)
        except StopIteration:
            pass
        return last

    t = [0.0]

    def clock():
        return t[0]

    def sleep(s):
        t[0] += s

    return lv.apply_verification(
        {"ok": True, "launched": True, "verified": True, "message": "Started."},
        names, before, timeout=timeout, interval=1.0,
        snapshot_fn=snap, sleep_fn=sleep, clock_fn=clock,
    )


def test_launcher_only_is_not_reported_as_game_open():
    before = {1: ("explorer.exe", "")}
    after = {1: ("explorer.exe", ""), 50: ("riotclientservices.exe", r"c:\riot games\riot client\riotclientservices.exe")}
    res = _run(before, [after], ["Valorant"])
    assert res["verified"] is False and res["launched"] is False
    assert res["status"] == "unconfirmed"
    assert "riotclientservices.exe" in res["message"]


def test_real_game_process_is_verified():
    before = {1: ("explorer.exe", "")}
    after = {**before, 60: ("valorant-win64-shipping.exe", r"c:\riot games\valorant\live\shooter.exe")}
    res = _run(before, [after], ["Valorant"])
    assert res["verified"] is True and res["evidence"] == ["valorant-win64-shipping.exe"]


def test_nothing_started_is_unconfirmed():
    res = _run({1: ("explorer.exe", "")}, [{1: ("explorer.exe", "")}], ["Notepad"])
    assert res["verified"] is False and "No new processes" in res["message"]


def test_already_running_app_counts():
    before = {1: ("discord.exe", r"c:\users\x\discord\discord.exe")}
    res = _run(before, [before], ["Discord"])
    assert res["verified"] is True and res.get("already_running") is True


def test_failed_launch_untouched():
    out = lv.apply_verification({"ok": False, "error": "x"}, ["a"], {})
    assert out == {"ok": False, "error": "x"}
