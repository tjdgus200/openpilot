"""Local-only enrollment and revocation for the PV5 phone viewer."""
import argparse
from contextlib import contextmanager
import hashlib
import hmac
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time
import base64

ROOT = Path("/data/pv5-park-view")
PUBLIC_PORT = 8443
PROXY_PORT = 8789
SESSION_SECONDS = 30 * 86400
PRIVATE_NETS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")))
VEHICLE_RE = re.compile(r"[0-9a-f]{32}\Z")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}\Z")
DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")


def configured():
  return (ROOT / "owner.json").is_file() or (ROOT / "owner.pv5pair").is_file()


def digest(secret):
  return hashlib.sha256(secret.encode("ascii")).hexdigest()


def matches(secret, expected):
  return (isinstance(secret, str) and bool(TOKEN_RE.fullmatch(secret)) and isinstance(expected, str) and
          bool(DIGEST_RE.fullmatch(expected)) and hmac.compare_digest(digest(secret), expected))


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


class HotspotStore:
  """Private enrollment state for the opt-in, phone-hosted Wi-Fi transport."""
  def __init__(self, root=ROOT):
    self.root = Path(root)
    self.file = self.root / "owner.pv5pair"
    self.auth_file = self.root / "hotspot-auth.json"

  def private(self):
    info = self.root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
      raise PermissionError("Viewer directory must be owned by the service user and mode 0700")

  def _read_json(self, path):
    try:
      self.private()
      info = path.lstat()
      if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        return {}
      value = json.loads(path.read_bytes())
      return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
      return {}

  def read_pair(self):
    if (self.root / "hotspot.pending").exists():
      return {}
    state = self._read_json(self.file)
    if (state.get("version") != 1 or not isinstance(state.get("vehicle"), str) or
        not VEHICLE_RE.fullmatch(state["vehicle"]) or not isinstance(state.get("ca"), str) or
        not isinstance(state.get("key"), str) or not TOKEN_RE.fullmatch(state["key"])):
      return {}
    try:
      der = base64.b64decode(state["ca"], validate=True)
      if not der or len(der) > 8192:
        return {}
    except (ValueError, TypeError):
      return {}
    return state

  def read_auth(self):
    if (self.root / "hotspot.pending").exists():
      return {}
    raw = self._read_json(self.auth_file)
    state = {name: value for name, value in raw.items()
             if name in ("refresh", "session", "enrolled_key") and isinstance(value, str) and DIGEST_RE.fullmatch(value)}
    for name in ("pair_until", "session_until"):
      value = raw.get(name)
      if isinstance(value, (int, float)) and math.isfinite(value):
        state[name] = value
    return state

  def auth_valid(self):
    """Distinguish an absent auth file from a malformed one; claims fail closed."""
    if not self.auth_file.exists():
      return False
    raw = self._read_json(self.auth_file)
    if not raw:
      return False
    allowed = {"refresh", "session", "enrolled_key", "pair_until", "session_until"}
    if set(raw) - allowed:
      return False
    for name in ("refresh", "session", "enrolled_key"):
      if name in raw and (not isinstance(raw[name], str) or not DIGEST_RE.fullmatch(raw[name])):
        return False
    for name in ("pair_until", "session_until"):
      if name in raw and (not isinstance(raw[name], (int, float)) or not math.isfinite(raw[name])):
        return False
    if not raw.get("refresh"):
      if any(name in raw for name in ("session", "session_until", "enrolled_key")) or "pair_until" not in raw:
        return False
    elif "session" in raw and "session_until" not in raw:
      return False
    elif "session_until" in raw and "session" not in raw:
      return False
    return True

  def _recover_pending_locked(self):
    pending_path = self.root / "hotspot.pending"
    pending = self._read_json(pending_path)
    if not pending:
      return
    pair, auth = pending.get("pair"), pending.get("auth")
    if isinstance(pair, dict) and isinstance(auth, dict):
      self.put(self.file, json.dumps(pair, separators=(",", ":")).encode("ascii"))
      self.put(self.auth_file, json.dumps(auth, separators=(",", ":")).encode("ascii"))
      pending_path.unlink(missing_ok=True)

  def recover(self):
    if not (self.root / "hotspot.pending").exists():
      return
    with self.locked():
      self._recover_pending_locked()

  def read(self):
    pair, auth = self.read_pair(), self.read_auth()
    if not pair:
      return {}
    return {"transport": "hotspot", "owner": "", "vehicle": pair["vehicle"],
            "session": auth.get("session", ""), "session_until": auth.get("session_until", 0)}

  @contextmanager
  def locked(self):
    import fcntl
    self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    self.private()
    fd = os.open(self.root / "hotspot.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock:
      fcntl.flock(lock, fcntl.LOCK_EX)
      yield

  def put(self, path, data):
    fd, name = tempfile.mkstemp(prefix=".pv5-", dir=self.root)
    temp = Path(name)
    try:
      os.fchmod(fd, 0o600)
      with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
      temp.replace(path)
      os.chmod(path, 0o600)
    finally:
      temp.unlink(missing_ok=True)

  def write_pair(self, state):
    self.put(self.file, json.dumps(state, separators=(",", ":")).encode("ascii"))

  def write_auth(self, state):
    self.put(self.auth_file, json.dumps(state, separators=(",", ":")).encode("ascii"))

  def initialize(self, vehicle=None):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with self.locked():
      self._recover_pending_locked()
      self.private()
      if any(path.exists() for path in (self.file, self.auth_file, self.root / "hotspot-ca.key",
                                         self.root / "hotspot.pending", self.root / "hotspot-server.pem")):
        raise FileExistsError("Hotspot pairing already initialized")
      vehicle = vehicle or secrets.token_hex(16)
      if not VEHICLE_RE.fullmatch(vehicle):
        raise ValueError("vehicle id must be 32 lowercase hexadecimal characters")
      from datetime import datetime, timedelta, timezone
      now = datetime.now(timezone.utc)
      ca_key = ec.generate_private_key(ec.SECP256R1())
      name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "PV5 Park View phone CA")])
      ca_cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(ca_key.public_key())
                 .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
                 .not_valid_after(now + timedelta(days=3650))
                 .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                 .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
                 .sign(ca_key, hashes.SHA256()))
      der = ca_cert.public_bytes(serialization.Encoding.DER)
      self.put(self.root / "hotspot-ca.key", ca_key.private_bytes(serialization.Encoding.PEM,
               serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
      self.write_pair({"version": 1, "vehicle": vehicle, "ca": base64.b64encode(der).decode("ascii"),
                       "key": secrets.token_urlsafe(32)})
      self.write_auth({"pair_until": time.time() + 900})
      return vehicle

  def fingerprint(self):
    pair = self.read_pair()
    if not pair:
      raise FileNotFoundError("Hotspot pairing is not initialized")
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    der = base64.b64decode(pair["ca"], validate=True)
    value = x509.load_der_x509_certificate(der).fingerprint(hashes.SHA256()).hex()[:12].upper()
    return "-".join(value[i:i + 4] for i in range(0, 12, 4))


  def rotate_pairing(self):
    with self.locked():
      self._recover_pending_locked()
      pair = self.read_pair()
      if not pair:
        raise FileNotFoundError("Initialize hotspot pairing first")
      pair["key"] = secrets.token_urlsafe(32)
      # Journal the complete replacement first: any process recovering a crash
      # completes both writes before it can serve either old or new credentials.
      self.put(self.root / "hotspot.pending", json.dumps({"pair": pair, "auth": {"pair_until": time.time() + 900}},
               separators=(",", ":")).encode("ascii"))
      self._recover_pending_locked()

  def enroll(self, key, refresh):
    if not isinstance(key, str) or not TOKEN_RE.fullmatch(key) or not isinstance(refresh, str) or not TOKEN_RE.fullmatch(refresh):
      return False
    with self.locked():
      self._recover_pending_locked()
      pair = self.read_pair()
      auth = self.read_auth()
      if not pair or not self.auth_valid():
        return False
      refresh_digest = digest(refresh)
      enrolled_key_digest = auth.get("enrolled_key", "")
      # A retry after the response was lost is accepted only for the same key
      # and same high-entropy client credential.
      if (matches(key, enrolled_key_digest) and
          hmac.compare_digest(refresh_digest, auth.get("refresh", ""))):
        return True
      if (auth.get("refresh") or time.time() >= auth.get("pair_until", 0) or
          not hmac.compare_digest(digest(key), digest(pair["key"]))):
        return False
      self.write_auth({"enrolled_key": digest(key), "refresh": refresh_digest})
      # Consume the presented key while keeping the public schema fixed.
      pair["key"] = secrets.token_urlsafe(32)
      self.write_pair(pair)
      return True

  def claim(self, vehicle, refresh):
    """Claim the sole phone slot during the local 15-minute arm window."""
    if (not isinstance(vehicle, str) or not VEHICLE_RE.fullmatch(vehicle) or
        not isinstance(refresh, str) or not TOKEN_RE.fullmatch(refresh)):
      return False
    with self.locked():
      self._recover_pending_locked()
      pair = self.read_pair()
      if not pair or not self.auth_valid() or vehicle != pair["vehicle"]:
        return False
      auth = self.read_auth()
      refresh_hash = digest(refresh)
      # Idempotence for a retry after the server committed but the response was lost.
      if auth.get("refresh"):
        return hmac.compare_digest(auth["refresh"], refresh_hash)
      if time.time() >= auth.get("pair_until", 0):
        return False
      self.write_auth({"refresh": refresh_hash, "pair_until": auth.get("pair_until", 0)})
      return True

  def issue_session(self, refresh):
    if not isinstance(refresh, str) or not TOKEN_RE.fullmatch(refresh):
      return None
    with self.locked():
      self._recover_pending_locked()
      auth = self.read_auth()
      if not hmac.compare_digest(digest(refresh), auth.get("refresh", "")):
        return None
      token = secrets.token_urlsafe(32)
      auth.update(session=digest(token), session_until=time.time() + SESSION_SECONDS)
      self.write_auth(auth)
      return token

  def disable(self):
    with self.locked():
      for path in (self.file, self.auth_file, self.root / "hotspot.pending", self.root / "hotspot-ca.key", self.root / "hotspot-server.pem"):
        path.unlink(missing_ok=True)


def open_phone_registration(root=None):
  """Locally arm hotspot phone registration for 15 minutes, without replacing an enrolled phone."""
  root = Path(root) if root is not None else ROOT
  owner, hotspot = OwnerStore(root), HotspotStore(root)
  with owner.locked():
    if owner.file.exists():
      raise ValueError("An existing direct/serve owner is configured")
    initialize = False
    with hotspot.locked():
      hotspot._recover_pending_locked()
      if hotspot.file.exists():
        pair = hotspot.read_pair()
        if not pair or not hotspot.auth_valid():
          raise PermissionError("Hotspot registration state is invalid")
        auth = hotspot.read_auth()
        if auth.get("refresh"):
          raise FileExistsError("A phone is already enrolled; rotate locally to replace it")
        auth["pair_until"] = time.time() + 900
        hotspot.write_auth(auth)
      else:
        remnants = (hotspot.auth_file, root / "hotspot-ca.key", root / "hotspot.pending", root / "hotspot-server.pem")
        if any(path.exists() for path in remnants):
          raise PermissionError("Incomplete hotspot registration state; refusing replacement")
        initialize = True
    if initialize:
      hotspot.initialize()
  return hotspot.fingerprint()


def make_hotspot_certificate(store, address):
  """Make/refresh the IP-SAN server leaf, signed by this install's stable CA."""
  from datetime import datetime, timedelta, timezone
  from cryptography import x509
  from cryptography.hazmat.primitives import hashes, serialization
  from cryptography.hazmat.primitives.asymmetric import ec
  from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
  pair = store.read_pair()
  if not pair:
    raise FileNotFoundError("Hotspot pairing is not initialized")
  ca_key_path = store.root / "hotspot-ca.key"
  info = ca_key_path.lstat()
  if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
    raise PermissionError("Hotspot CA key must be owner-only")
  ca_key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
  ca_cert = x509.load_der_x509_certificate(base64.b64decode(pair["ca"], validate=True))
  if ca_key.public_key().public_numbers() != ca_cert.public_key().public_numbers():
    raise PermissionError("Hotspot CA key does not match the paired CA certificate")
  now = datetime.now(timezone.utc)
  leaf_path = store.root / "hotspot-server.pem"
  try:
    cert = x509.load_pem_x509_certificate(leaf_path.read_bytes().split(b"-----END PRIVATE KEY-----\n", 1)[1])
    sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    current_ips = sans.get_values_for_type(x509.IPAddress)
    expiry = cert.not_valid_after.replace(tzinfo=timezone.utc)
    if current_ips == [address] and expiry > now + timedelta(days=14):
      return
  except (OSError, ValueError, x509.ExtensionNotFound, IndexError):
    pass
  leaf = ec.generate_private_key(ec.SECP256R1())
  subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, str(address))])
  cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_cert.subject).public_key(leaf.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
          .not_valid_after(now + timedelta(days=180))
          .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
          .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), critical=False)
          .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
          .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
  pem = serialization.Encoding.PEM
  store.put(leaf_path, leaf.private_bytes(pem, serialization.PrivateFormat.PKCS8,
             serialization.NoEncryption()) + cert.public_bytes(pem))


def main():
  parser = argparse.ArgumentParser(description="Run locally as the openpilot service user. Output is private.")
  commands = parser.add_subparsers(dest="command", required=True)
  commands.add_parser("init-direct").add_argument("address", type=ipaddress.IPv4Address)
  proxy = commands.add_parser("init-serve")
  proxy.add_argument("hostname")
  proxy.add_argument("owner_login")
  commands.add_parser("pair")
  commands.add_parser("disable")
  commands.add_parser("init-hotspot").add_argument("--vehicle", help="32 lowercase hex install identity (random by default)")
  args = parser.parse_args()
  store = OwnerStore()
  hotspot = HotspotStore()
  with store.locked():
    state = store.read()
    if args.command == "disable":
      if hotspot.file.exists():
        hotspot.disable()
      else:
        store.file.unlink(missing_ok=True)
      return
    if args.command == "init-hotspot":
      if store.file.exists():
        parser.error("Disable the existing direct/serve transport before enabling hotspot mode")
      try:
        vehicle = hotspot.initialize(args.vehicle)
      except (ValueError, FileExistsError) as error:
        parser.error(str(error))
      print("Private phone hotspot registration armed for vehicle", vehicle)
      print("Phone CA SHA-256:", hotspot.fingerprint())
      return
    if args.command == "pair" and hotspot.file.exists():
      hotspot.rotate_pairing()
      print("Phone pairing key rotated; existing phone sessions revoked")
      print("Phone CA SHA-256:", hotspot.fingerprint())
      return
    if args.command.startswith("init-") and store.file.exists():
      parser.error("Already enabled. Use pair to replace the phone, or disable before changing transport.")
    if args.command.startswith("init-") and hotspot.file.exists():
      parser.error("Disable the existing hotspot transport before enabling direct/serve mode")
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
