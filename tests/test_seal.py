"""Tests for seal."""

import shutil
import subprocess
import tarfile

import pytest

from rogkit_package.bin import seal

needs_age = pytest.mark.skipif(not (shutil.which("age") and shutil.which("age-keygen")),
                               reason="age not installed")
needs_7z = pytest.mark.skipif(not seal.find_7z(), reason="7-Zip not installed")


@pytest.fixture
def keypair(tmp_path):
    """An age identity file and its public key, so tests need no passphrase prompt."""
    key = tmp_path / "key.txt"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    pub = subprocess.run(["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True)
    return key, pub.stdout.strip()


def test_main_is_callable():
    assert callable(seal.main)


def test_random_name_hides_original(tmp_path):
    out = seal.random_name(".age", tmp_path)
    assert out.suffix == ".age" and len(out.stem) == 8 and not out.exists()


def test_detect_backend(tmp_path):
    a, z, x = tmp_path / "a", tmp_path / "z", tmp_path / "x"
    a.write_bytes(b"age-encryption.org/v1\n...")
    z.write_bytes(seal.SEVENZIP_MAGIC + b"rest")
    x.write_bytes(b"hello")
    assert seal.detect_backend(a) == "age"
    assert seal.detect_backend(z) == "7z"
    assert seal.detect_backend(x) is None


def test_move_out_refuses_to_overwrite(tmp_path):
    staging, dest = tmp_path / "s", tmp_path / "d"
    staging.mkdir()
    dest.mkdir()
    (staging / "f.txt").write_text("new")
    (dest / "f.txt").write_text("old")
    with pytest.raises(FileExistsError):
        seal.move_out(staging, dest)
    assert (dest / "f.txt").read_text() == "old"


def test_no_backend_gives_install_help(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(seal, "find_age", lambda: None)
    monkeypatch.setattr(seal, "find_7z", lambda: None)
    monkeypatch.setenv("ROGKIT_CWD", str(tmp_path))
    (tmp_path / "f.txt").write_text("x")
    assert seal.main(["f.txt"]) == 1
    err = capsys.readouterr().err
    assert "age" in err and "7-Zip" in err and "install" in err


def test_pick_backend_prefers_age(monkeypatch):
    monkeypatch.setattr(seal, "find_age", lambda: "/bin/age")
    monkeypatch.setattr(seal, "find_7z", lambda: "/bin/7zz")
    assert seal.pick_backend(None) == ("age", "/bin/age")
    assert seal.pick_backend("7z") == ("7z", "/bin/7zz")
    monkeypatch.setattr(seal, "find_age", lambda: None)
    assert seal.pick_backend(None) == ("7z", "/bin/7zz")
    assert seal.pick_backend("age") is None


@needs_age
def test_age_round_trip_folder(tmp_path, keypair):
    key, pub = keypair
    src = tmp_path / "secret stuff"
    src.mkdir()
    (src / "report.pdf").write_bytes(b"%PDF top secret")
    out = seal.random_name(".age", tmp_path)
    seal.seal_age(src, out, shutil.which("age"), ["-r", pub])
    assert b"report.pdf" not in out.read_bytes()
    assert b"secret stuff" not in out.read_bytes()

    dest = tmp_path / "dest"
    dest.mkdir()
    opened = seal.open_age(out, dest, shutil.which("age"), ["-i", str(key)])
    assert opened == [dest / "secret stuff"]
    assert (dest / "secret stuff" / "report.pdf").read_bytes() == b"%PDF top secret"
    assert not list(dest.glob(".seal-*"))


@needs_age
def test_age_output_works_with_plain_tar(tmp_path, keypair):
    """The recipient's command (age -d | tar -xzf -) must work without rogkit."""
    key, pub = keypair
    src = tmp_path / "note.txt"
    src.write_text("hi")
    out = tmp_path / "x.age"
    seal.seal_age(src, out, shutil.which("age"), ["-r", pub])
    dest = tmp_path / "dest"
    dest.mkdir()
    subprocess.run(f"age -d -i {key} {out} | tar -xzf -", shell=True, cwd=dest, check=True)
    assert (dest / "note.txt").read_text() == "hi"


@needs_age
def test_age_wrong_key_fails_cleanly(tmp_path, keypair):
    _, pub = keypair
    other = tmp_path / "other.txt"
    subprocess.run(["age-keygen", "-o", str(other)], check=True, capture_output=True)
    src = tmp_path / "note.txt"
    src.write_text("hi")
    out = tmp_path / "x.age"
    seal.seal_age(src, out, shutil.which("age"), ["-r", pub])
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(RuntimeError):
        seal.open_age(out, dest, shutil.which("age"), ["-i", str(other)])
    assert list(dest.iterdir()) == []


@needs_7z
def test_7z_round_trip_hides_names(tmp_path):
    src = tmp_path / "report.pdf"
    src.write_bytes(b"%PDF top secret")
    out = tmp_path / "x.7z"
    seal.seal_7z(src, out, seal.find_7z(), password="pw")
    assert b"report.pdf" not in out.read_bytes()
    dest = tmp_path / "dest"
    dest.mkdir()
    assert seal.open_7z(out, dest, seal.find_7z(), password="pw") == [dest / "report.pdf"]



def test_make_password_is_letters_digits_underscores():
    pw = seal.make_password()
    assert len(pw) == seal.PASSWORD_LENGTH
    assert set(pw) <= set(seal.PASSWORD_ALPHABET)
    assert seal.make_password() != pw


def test_instructions_name_the_exact_command(tmp_path):
    text = seal.recipient_instructions("age", tmp_path / "k3f9x2ab.age")
    assert "age -d k3f9x2ab.age | tar -xzf -" in text
    assert "brew install age" in text


@needs_age
def test_age_password_round_trip(tmp_path):
    """seal types the generated password; the recipient's own command opens it."""
    src = tmp_path / "report.pdf"
    src.write_bytes(b"%PDF top secret")
    out = tmp_path / "x.age"
    password = seal.make_password()
    seal.seal_age_password(src, out, shutil.which("age"), password)
    assert out.read_bytes().startswith(seal.AGE_MAGIC)
    assert b"report.pdf" not in out.read_bytes()

    dest = tmp_path / "dest"
    dest.mkdir()
    code, said = seal.run_with_passphrase(
        [shutil.which("age"), "-d", "-o", str(tmp_path / "d.tar.gz"), str(out)], password)
    assert code == 0, said
    subprocess.run(["tar", "-xzf", str(tmp_path / "d.tar.gz")], cwd=dest, check=True)
    assert (dest / "report.pdf").read_bytes() == b"%PDF top secret"


@needs_age
def test_age_wrong_password_fails(tmp_path):
    src = tmp_path / "note.txt"
    src.write_text("hi")
    out = tmp_path / "x.age"
    seal.seal_age_password(src, out, shutil.which("age"), "right_password_1")
    code, _ = seal.run_with_passphrase(
        [shutil.which("age"), "-d", "-o", str(tmp_path / "d"), str(out)], "wrong_password_2")
    assert code != 0


def test_main_generates_password_and_prints_instructions(monkeypatch, tmp_path, capsys):
    calls = {}
    monkeypatch.setattr(seal, "find_age", lambda: "/bin/age")
    monkeypatch.setattr(seal, "seal_age_password",
                        lambda src, out, age, pw: calls.update(src=src, out=out, pw=pw))
    monkeypatch.setattr("rogkit_package.bin.clipboard.copy_to_clipboard", lambda *a, **k: False)
    monkeypatch.setenv("ROGKIT_CWD", str(tmp_path))
    (tmp_path / "f.txt").write_text("x")
    assert seal.main(["f.txt"]) == 0
    printed = capsys.readouterr().out
    assert f"age -d {calls['out'].name} | tar -xzf -" in printed
    assert calls["pw"] in printed


@needs_7z
def test_main_7z_ask_then_decrypt(monkeypatch, tmp_path):
    """--7z --ask locks with the typed password, and seal -d opens it with the same one."""
    typed = []
    monkeypatch.setattr(seal.getpass, "getpass", lambda prompt="": typed.append(prompt) or "my own pw")
    monkeypatch.setattr("rogkit_package.bin.clipboard.copy_to_clipboard", lambda *a, **k: False)
    monkeypatch.setenv("ROGKIT_CWD", str(tmp_path))
    (tmp_path / "f.txt").write_text("secret")
    (tmp_path / "out").mkdir()
    assert seal.main(["--7z", "--ask", "f.txt"]) == 0
    assert len(typed) == 2  # asked, then confirmed
    sealed = next(tmp_path.glob("*.7z"))
    assert seal.main(["-d", "-o", "out", sealed.name]) == 0
    assert len(typed) == 3
    assert (tmp_path / "out" / "f.txt").read_text() == "secret"


@needs_7z
def test_7z_wrong_password_fails_cleanly(tmp_path):
    src = tmp_path / "note.txt"
    src.write_text("hi")
    out = tmp_path / "x.7z"
    seal.seal_7z(src, out, seal.find_7z(), password="right")
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(RuntimeError):
        seal.open_7z(out, dest, seal.find_7z(), password="wrong")
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("answers", [["one", "two"], [""]])
def test_7z_ask_rejects_mismatch_or_empty(monkeypatch, tmp_path, answers):
    replies = iter(answers)
    monkeypatch.setattr(seal, "find_7z", lambda: "/bin/7zz")
    monkeypatch.setattr(seal.getpass, "getpass", lambda prompt="": next(replies))
    monkeypatch.setenv("ROGKIT_CWD", str(tmp_path))
    (tmp_path / "f.txt").write_text("x")
    assert seal.main(["--7z", "--ask", "f.txt"]) == 1
    assert not list(tmp_path.glob("*.7z"))


@needs_age
@pytest.mark.parametrize("with_password", [True, False])
def test_age_leaves_out_the_owner(tmp_path, keypair, with_password):
    key, pub = keypair
    age = shutil.which("age")
    src = tmp_path / "folder"
    src.mkdir()
    (src / "note.txt").write_text("hi")
    out, plain = tmp_path / "x.age", tmp_path / "x.tar.gz"
    if with_password:
        seal.seal_age_password(src, out, age, "a_password_1")
        code, said = seal.run_with_passphrase([age, "-d", "-o", str(plain), str(out)], "a_password_1")
        assert code == 0, said
    else:
        seal.seal_age(src, out, age, ["-r", pub])
        subprocess.run([age, "-d", "-i", str(key), "-o", str(plain), str(out)], check=True)
    with tarfile.open(plain) as tar:
        members = tar.getmembers()
    assert [m.name for m in members] == ["folder", "folder/note.txt"]
    assert {(m.uid, m.gid, m.uname, m.gname) for m in members} == {(0, 0, "", "")}
