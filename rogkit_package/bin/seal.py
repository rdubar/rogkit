#!/usr/bin/env python3
"""Encrypt a file or folder for sending, hiding its name behind a random filename.

    seal report.pdf          -> k3f9x2ab.age   (asks for a passphrase)
    seal -d k3f9x2ab.age     -> report.pdf     (asks for the passphrase)

The file or folder is packed into a tar first, so its real name sits inside the
encrypted part. The output gets a random name, so neither the storage service nor
anyone looking can tell what it is.

Backends: age (default, https://age-encryption.org) or 7-Zip with encrypted headers
(--7z). The recipient doesn't need rogkit: seal prints the one command they run.
"""

from __future__ import annotations

import argparse
import getpass
import os
import platform
import pty
import secrets
import shutil
import string
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from ..settings import get_invoking_cwd

try:
    from rich.console import Console
    from rich.text import Text

    console = Console()
    RICH_AVAILABLE = True
except ModuleNotFoundError:  # pragma: no cover
    console = None  # type: ignore[assignment]
    RICH_AVAILABLE = False


AGE_MAGIC = b"age-encryption.org/"
SEVENZIP_MAGIC = b"7z\xbc\xaf\x27\x1c"
SEVENZIP_NAMES = ("7zz", "7z", "7za")
PASSWORD_LENGTH = 20
PASSWORD_ALPHABET = string.ascii_letters + string.digits + "_"


def _print_message(message: str, *, style: str | None = None) -> None:
    """Print with optional Rich styling and a plain fallback."""
    if RICH_AVAILABLE:
        console.print(Text(message, style=style) if style else message)
    else:
        print(message)


# --------------------------------------------------------------------------- tools


def find_age() -> str | None:
    """Return the age binary, or None."""
    return shutil.which("age")


def find_7z() -> str | None:
    """Return a 7-Zip binary (7zz, 7z or 7za), or None."""
    for name in SEVENZIP_NAMES:
        if found := shutil.which(name):
            return found
    return None


def install_help() -> str:
    """How to install age or 7-Zip on this kind of machine."""
    system = platform.system()
    if system == "Darwin":
        age, sz = "brew install age", "brew install sevenzip"
    elif system == "Windows":
        age, sz = "winget install FiloSottile.age", "winget install 7zip.7zip"
    else:
        age, sz = "sudo apt install age   (or your distro's package)", "sudo apt install 7zip"
    return (
        "seal needs age (recommended) or 7-Zip.\n"
        f"  age:    {age}\n"
        "          https://age-encryption.org: small, modern, one binary\n"
        f"  7-Zip:  {sz}\n"
        "          https://www.7-zip.org: handy if the recipient prefers double-clicking"
    )


def pick_backend(choice: str | None) -> tuple[str, str] | None:
    """Return (backend, binary) for 'age', '7z' or None (age first, then 7z)."""
    order = [choice] if choice else ["age", "7z"]
    for name in order:
        binary = find_age() if name == "age" else find_7z()
        if binary:
            return name, binary
    return None


def detect_backend(path: Path) -> str | None:
    """Tell an age file from a 7z file by its first bytes."""
    with path.open("rb") as handle:
        head = handle.read(32)
    if head.startswith(AGE_MAGIC):
        return "age"
    if head.startswith(SEVENZIP_MAGIC):
        return "7z"
    return None


# --------------------------------------------------------------------------- paths


def random_name(suffix: str, folder: Path) -> Path:
    """A random, unused filename like k3f9x2ab.age in folder."""
    alphabet = "abcdefghijkmnpqrstuvwxyz23456789"
    while True:
        stem = "".join(secrets.choice(alphabet) for _ in range(8))
        out = folder / f"{stem}{suffix}"
        if not out.exists():
            return out


def resolve_target(words: list[str], cwd: Path) -> Path | None:
    """A real file or folder path wins; otherwise look the file up by name."""
    p = Path(" ".join(words)).expanduser()
    p = p if p.is_absolute() else cwd / p
    if p.exists():
        return p.resolve()
    try:
        from .findfile import find_file

        return find_file(words, cwd=cwd)
    except FileNotFoundError:
        return None


def move_out(staging: Path, dest: Path) -> list[Path]:
    """Move everything from staging into dest, refusing to overwrite anything."""
    items = sorted(staging.iterdir())
    clashes = [dest / i.name for i in items if (dest / i.name).exists()]
    if clashes:
        names = ", ".join(c.name for c in clashes)
        raise FileExistsError(f"already exists in {dest}: {names}")
    moved = []
    for item in items:
        target = dest / item.name
        shutil.move(str(item), target)
        moved.append(target)
    return moved


# --------------------------------------------------------------------------- password


def make_password(length: int = PASSWORD_LENGTH) -> str:
    """A password from rogkit's pw generator: letters, digits and underscores only.

    Easy to read out, paste and double-click; 20 characters is about 119 bits.
    """
    from .pw import PasswordGenerator

    gen = PasswordGenerator(length=length, special=False)
    gen.alphabet = PASSWORD_ALPHABET
    return gen.generate_and_store_password()


def ask_password(confirm: bool = False) -> str:
    """Ask for a password at the terminal without showing it; twice if confirm.

    7-Zip needs this: a bare -p means an empty password, and leaving -p out makes it
    prompt on stdout, which we hide.
    """
    password = getpass.getpass("Password: ")
    if not password:
        raise RuntimeError("no password given")
    if confirm and getpass.getpass("Confirm password: ") != password:
        raise RuntimeError("the passwords don't match; nothing was written")
    return password


def run_with_passphrase(args: list[str], password: str) -> tuple[int, str]:
    """Run age in a pseudo-terminal, typing password at each passphrase prompt.

    age only reads passphrases from a terminal (no flag or env var), so we give it one.
    Returns (exit code, what age printed).
    """
    pid, fd = pty.fork()
    if pid == 0:  # child
        try:
            os.execvp(args[0], args)
        finally:
            os._exit(127)
    output, pending, answered = b"", b"", 0
    try:
        while True:
            try:
                chunk = os.read(fd, 1024)
            except OSError:  # EIO: the child closed the terminal
                break
            if not chunk:
                break
            output += chunk
            pending += chunk
            if b"passphrase" in pending.lower() and pending.rstrip().endswith(b":"):
                if answered >= 2:  # asked again: it didn't take
                    os.kill(pid, 9)
                    break
                os.write(fd, password.encode() + b"\n")
                answered += 1
                pending = b""
    except BaseException:
        os.kill(pid, 9)
        os.waitpid(pid, 0)
        raise
    finally:
        os.close(fd)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status), output.decode(errors="replace")


# --------------------------------------------------------------------------- age


def drop_owner(info: tarfile.TarInfo) -> tarfile.TarInfo:
    """Tar filter: leave out the account and group that own the file."""
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def seal_age_password(src: Path, out: Path, age: str, password: str) -> None:
    """tar+gzip src, then encrypt it with age using password."""
    with tempfile.TemporaryDirectory(prefix="seal-") as tmp:
        plain = Path(tmp) / "data.tar.gz"
        with tarfile.open(plain, "w:gz") as tar:
            tar.add(src, arcname=src.name, filter=drop_owner)
        try:
            code, said = run_with_passphrase([age, "-p", "-o", str(out), str(plain)], password)
        except BaseException:
            out.unlink(missing_ok=True)
            raise
    if code != 0:
        out.unlink(missing_ok=True)
        raise RuntimeError(f"age did not finish; nothing was written\n{said.strip()}")


def seal_age(src: Path, out: Path, age: str, key_args: list[str] | None = None) -> None:
    """tar+gzip src and pipe it through age into out (age asks for the passphrase)."""
    args = [age, *(key_args or ["-p"]), "-o", str(out)]
    proc = subprocess.Popen(args, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        try:
            with tarfile.open(fileobj=proc.stdin, mode="w|gz") as tar:
                tar.add(src, arcname=src.name, filter=drop_owner)
        except BrokenPipeError:
            pass
        finally:
            proc.stdin.close()
        ok = proc.wait() == 0
    except BaseException:  # Ctrl-C: don't leave half a file behind
        proc.kill()
        out.unlink(missing_ok=True)
        raise
    if not ok:
        out.unlink(missing_ok=True)
        raise RuntimeError("age did not finish; nothing was written")


def open_age(sealed: Path, dest: Path, age: str, key_args: list[str] | None = None) -> list[Path]:
    """Decrypt sealed with age and unpack it into dest."""
    args = [age, "-d", *(key_args or []), str(sealed)]
    with tempfile.TemporaryDirectory(dir=dest, prefix=".seal-") as tmp:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE)
        assert proc.stdout is not None
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|*") as tar:
                tar.extractall(tmp, filter="data")
        except tarfile.ReadError:
            pass  # age failed (wrong passphrase); reported below
        finally:
            proc.stdout.close()
        if proc.wait() != 0:
            raise RuntimeError("age could not decrypt it (wrong passphrase or key?)")
        return move_out(Path(tmp), dest)


# --------------------------------------------------------------------------- 7z


def seal_7z(src: Path, out: Path, sz: str, password: str) -> None:
    """Pack src into an encrypted 7z with encrypted headers (names hidden)."""
    run = subprocess.run([sz, "a", "-t7z", "-mhe=on", f"-p{password}", str(out), src.name],
                         cwd=src.parent, stdout=subprocess.DEVNULL)
    if run.returncode != 0:
        out.unlink(missing_ok=True)
        raise RuntimeError("7-Zip did not finish; nothing was written")


def open_7z(sealed: Path, dest: Path, sz: str, password: str) -> list[Path]:
    """Extract an encrypted 7z into dest."""
    with tempfile.TemporaryDirectory(dir=dest, prefix=".seal-") as tmp:
        run = subprocess.run([sz, "x", f"-p{password}", f"-o{tmp}", str(sealed)], stdout=subprocess.DEVNULL)
        if run.returncode != 0:
            raise RuntimeError("7-Zip could not open it (wrong password?)")
        return move_out(Path(tmp), dest)


# --------------------------------------------------------------------------- CLI


def recipient_instructions(backend: str, out: Path) -> str:
    """Step-by-step instructions to send with the file (the password goes separately)."""
    name = out.name
    if backend == "age":
        return (
            f"To open {name}:\n"
            f"1. Install age (once):\n"
            f"     Mac:     brew install age\n"
            f"     Windows: winget install FiloSottile.age\n"
            f"     Linux:   sudo apt install age\n"
            f"2. Open a terminal in the folder with {name} and run:\n"
            f"     age -d {name} | tar -xzf -\n"
            f"3. Type the password I send you separately and press Enter.\n"
            f"The original file appears in that folder."
        )
    return (
        f"To open {name}:\n"
        f"1. Install 7-Zip (Windows: 7-zip.org) or Keka (Mac: keka.io).\n"
        f"2. Double-click {name}, or in a terminal run:  7zz x {name}\n"
        f"3. Type the password I send you separately.\n"
        f"The original file appears in that folder."
    )


def report_sealed(backend: str, out: Path, password: str | None) -> None:
    """Show the sealed file, the instructions to send, and the password."""
    instructions = recipient_instructions(backend, out)
    _print_message(f"Sealed:  {out}", style="bold green")
    _print_message("\nSend this with the file:\n", style="cyan")
    print(instructions)
    copied = False
    try:
        from .clipboard import copy_to_clipboard

        copied = copy_to_clipboard(instructions, verbose=False)
    except Exception:  # clipboard is a nicety
        pass
    if copied:
        _print_message("(instructions copied to the clipboard)", style="dim")
    if password:
        _print_message("\nPassword (send it a different way, e.g. by text message):", style="yellow")
        _print_message(f"  {password}", style="bold yellow")


def show_tools() -> int:
    """Print which backends are available."""
    age, sz = find_age(), find_7z()
    _print_message(f"age:   {age or 'not found'}", style="green" if age else "red")
    _print_message(f"7-Zip: {sz or 'not found'}", style="green" if sz else "red")
    if not (age or sz):
        _print_message("\n" + install_help())
        return 1
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        prog="seal",
        description="Encrypt a file or folder for sending (Dropbox, email...), hiding its name "
                    "behind a random filename. Uses age by default, 7-Zip with --7z.",
        epilog="examples:\n"
               "  seal report.pdf            encrypt -> k3f9x2ab.age\n"
               "  seal ~/Documents/taxes     a whole folder\n"
               "  seal --7z report.pdf       7-Zip with encrypted headers -> k3f9x2ab.7z\n"
               "  seal -d k3f9x2ab.age       decrypt, restoring report.pdf\n"
               "  seal --tools               which backends are installed\n\n"
               "seal makes a password (letters, digits, _) and prints instructions to\n"
               "send with the file. Send the password by a different route.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("target", nargs="*", help="file or folder to seal (or a sealed file with -d)")
    parser.add_argument("-d", "--decrypt", action="store_true", help="open a sealed file")
    backend = parser.add_mutually_exclusive_group()
    backend.add_argument("--age", dest="backend", action="store_const", const="age",
                         help="use age (the default when installed)")
    backend.add_argument("--7z", dest="backend", action="store_const", const="7z",
                         help="use 7-Zip with encrypted headers")
    parser.add_argument("-o", "--out", help="folder to write into (default: current folder)")
    parser.add_argument("--ask", action="store_true",
                        help="type your own passphrase instead of generating one")
    parser.add_argument("--tools", action="store_true", help="show which backends are installed")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    args = parse_args(argv)
    cwd = get_invoking_cwd()

    if args.tools:
        return show_tools()
    if not args.target:
        print("error: give a file or folder to seal (seal -h for help)", file=sys.stderr)
        return 2

    dest = Path(args.out).expanduser() if args.out else cwd
    dest = dest if dest.is_absolute() else cwd / dest
    if not dest.is_dir():
        print(f"error: not a folder: {dest}", file=sys.stderr)
        return 1

    target = resolve_target(args.target, cwd)
    if not target:
        print(f"error: not found: {' '.join(args.target)}", file=sys.stderr)
        return 1

    try:
        if args.decrypt:
            if not target.is_file():
                print(f"error: not a file: {target}", file=sys.stderr)
                return 1
            kind = args.backend or detect_backend(target)
            if not kind:
                print(f"error: {target.name} is not an age or 7z file", file=sys.stderr)
                return 1
            chosen = pick_backend(kind)
            if not chosen:
                print(f"error: {target.name} needs {kind}, which isn't installed.\n\n{install_help()}",
                      file=sys.stderr)
                return 1
            if kind == "age":
                opened = open_age(target, dest, chosen[1])
            else:
                opened = open_7z(target, dest, chosen[1], ask_password())
            for path in opened:
                _print_message(f"Opened: {path}", style="green")
            return 0

        chosen = pick_backend(args.backend)
        if not chosen:
            wanted = f"{args.backend} isn't installed.\n\n" if args.backend else ""
            print(f"error: {wanted}{install_help()}", file=sys.stderr)
            return 1
        kind, binary = chosen
        out = random_name(".age" if kind == "age" else ".7z", dest)
        password = None if args.ask else make_password()
        _print_message(f"Sealing {target.name} with {kind}...", style="cyan")
        if kind == "age":
            if password:
                seal_age_password(target, out, binary, password)
            else:
                seal_age(target, out, binary)
        else:
            seal_7z(target, out, binary, password or ask_password(confirm=True))
        report_sealed(kind, out, password)
        return 0
    except (RuntimeError, FileExistsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\ncancelled", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
