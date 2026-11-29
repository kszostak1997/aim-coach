from aimcoach.deadlock import steam

LOGINUSERS = '''"users"
{
\t"76561198000000001"
\t{
\t\t"AccountName"\t\t"alt"
\t\t"PersonaName"\t\t"Alt \\"quoted\\""
\t\t"MostRecent"\t\t"0"
\t\t"Timestamp"\t\t"1700000000"
\t}
\t"76561198012345678"
\t{
\t\t"AccountName"\t\t"main"
\t\t"PersonaName"\t\t"Main"
\t\t"MostRecent"\t\t"1"
\t\t"Timestamp"\t\t"1690000000"
\t}
}
'''


def test_steamid_conversion():
    assert steam.steamid64_to_3(76561198012345678) == 52079950
    assert steam.steamid3_to_64(52079950) == 76561198012345678


def test_vdf_and_current_account(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "loginusers.vdf").write_text(LOGINUSERS)
    users = steam.read_login_users(tmp_path)
    assert {u.account_name for u in users} == {"alt", "main"}
    assert users[0].persona_name == 'Alt "quoted"'
    acct = steam.current_account(tmp_path)
    assert acct.account_name == "main" and acct.account_id == 52079950


def test_fallback_to_newest_timestamp(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "loginusers.vdf").write_text(LOGINUSERS.replace('"1"', '"0"'))
    assert steam.current_account(tmp_path).account_name == "alt"


def test_deadlock_install_and_replay_candidates(tmp_path):
    lib2 = tmp_path / "lib2"
    (tmp_path / "steamapps").mkdir()
    (tmp_path / "steamapps" / "libraryfolders.vdf").write_text(
        f'"libraryfolders" {{ "0" {{ "path" "{tmp_path}" }} "1" {{ "path" "{lib2}" }} }}')
    (lib2 / "steamapps" / "common" / "Deadlock").mkdir(parents=True)
    (lib2 / "steamapps" / "appmanifest_1422450.acf").write_text(
        '"AppState" { "appid" "1422450" "installdir" "Deadlock" }')
    inst = steam.find_deadlock_install(tmp_path)
    assert inst == lib2 / "steamapps" / "common" / "Deadlock"
    cands = steam.replay_folder_candidates(tmp_path, override="X:/r")
    assert cands[0].as_posix() == "X:/r"
    assert inst / "game" / "citadel" / "replays" in cands
