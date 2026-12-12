"""Local-only enrollment and revocation for the PV5 phone viewer."""
import argparse
from contextlib import contextmanager
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time

ROOT = Path("/data/pv5-park-view")
PUBLIC_PORT = 8443
PROXY_PORT = 8789
SESSION_SECONDS = 30 * 86400
PRIVATE_NETS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")))


def configured():
  return (ROOT / "owner.json").is_file()


def digest(secret):
  return hashlib.sha256(secret.encode("ascii")).hexdigest()


def matches(secret, expected):
  return isinstance(secret, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{43}", secret)) and hmac.compare_digest(digest(secret), expected)


class OwnerStore:
  def __init__(self, root=ROOT):
    self.root = root
    self.file = root / "owner.json"

  def private(self):
    info = self.root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
      raise PermissionError("Viewer directory must be owned by the service user and mode 0700")

  def read(self):
    try:
      self.private()
      info = self.file.lstat()
      if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        return {}
      state = json.loads(self.file.read_bytes())
      return state if isinstance(state, dict) else {}
    except (ValueError, OSError):
      return {}

  @contextmanager
  def locked(self):
    import fcntl
    self.root.mkdir(mode=0o700, exist_ok=True)
    self.private()
    fd = os.open(self.root / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock:
      fcntl.flock(lock, fcntl.LOCK_EX)
      yield

  def put(self, path, data):
    with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as f:
      temp = Path(f.name)
      try:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
      except BaseException:
        temp.unlink(missing_ok=True)
        raise
    try:
      temp.replace(path)
    finally:
      temp.unlink(missing_ok=True)

  def save(self, state):
    self.put(self.file, json.dumps(state).encode())

  def rotate(self, state):
    key = secrets.token_urlsafe(32)
    state.update(pair=digest(key), pair_until=time.time() + 900, session="", session_until=0)
    self.save(state)
    return key

  def redeem(self, key, expected_origin, expected_owner):
    with self.locked():
      state = self.read()
      if (state.get("origin") != expected_origin or state.get("owner") != expected_owner
          or time.time() >= state.get("pair_until", 0) or not matches(key, state.get("pair", ""))):
        return None
      token = secrets.token_urlsafe(32)
      state.update(pair="", pair_until=0, session=digest(token), session_until=time.time() + SESSION_SECONDS)
      self.save(state)
      return token


def make_certificates(store, address):
  from datetime import datetime, timedelta, timezone
  from cryptography import x509
  from cryptography.hazmat.primitives import hashes, serialization
  from cryptography.hazmat.primitives.asymmetric import ec
  from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

  now = datetime.now(timezone.utc)
  ca = ec.generate_private_key(ec.SECP256R1())
  leaf = ec.generate_private_key(ec.SECP256R1())
  ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "PV5 Park View personal CA")])
  def certificate(subject, key):
    return (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5)))
  ca_cert = (certificate(ca_name, ca).not_valid_after(now + timedelta(days=400))
             .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
             .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
             .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca.public_key()), critical=False)
             .sign(ca, hashes.SHA256()))
  name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, str(address))])
  cert = (certificate(name, leaf).not_valid_after(now + timedelta(days=180))
          .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
          .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), critical=False)
          .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
          .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.public_key()), critical=False)
          .sign(ca, hashes.SHA256()))
  pem = serialization.Encoding.PEM
  store.put(store.root / "phone-ca.crt", ca_cert.public_bytes(pem))
  store.put(store.root / "server.pem", leaf.private_bytes(pem, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()) + cert.public_bytes(pem))
  return ca_cert.fingerprint(hashes.SHA256()).hex()


def main():
  parser = argparse.ArgumentParser(description="Run locally as the openpilot service user. Output is private.")
  commands = parser.add_subparsers(dest="command", required=True)
  commands.add_parser("init-direct").add_argument("address", type=ipaddress.IPv4Address)
  proxy = commands.add_parser("init-serve")
  proxy.add_argument("hostname")
  proxy.add_argument("owner_login")
  commands.add_parser("pair")
  commands.add_parser("disable")
  args = parser.parse_args()
  store = OwnerStore()
  with store.locked():
    state = store.read()
    if args.command == "disable":
      store.file.unlink(missing_ok=True)
      return
    if args.command.startswith("init-") and store.file.exists():
      parser.error("Already enabled. Use pair to replace the phone, or disable before changing transport.")
    if args.command == "init-direct":
      if not any(args.address in net for net in PRIVATE_NETS):
        parser.error("Choose one private LAN/VPN IPv4 address on the device")
      fingerprint = make_certificates(store, args.address)
      print("Phone CA SHA-256:", fingerprint)
      state = {"transport": "direct", "bind": str(args.address), "origin": f"https://{args.address}:{PUBLIC_PORT}", "owner": ""}
    elif args.command == "init-serve":
      hostname = args.hostname.lower()
      if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+\.ts\.net", hostname) or not re.fullmatch(r"[!-~]{1,254}", args.owner_login):
        parser.error("Invalid tailnet hostname or owner login")
      state = {"transport": "serve", "bind": "127.0.0.1", "origin": f"https://{hostname}:{PUBLIC_PORT}", "owner": args.owner_login}
    if not state:
      parser.error("Initialize a private transport first")
    key = store.rotate(state)
    print(f"Open privately on the owner's phone within 15 minutes:\n{state['origin']}/#key={key}")


if __name__ == "__main__":
  main()
