"""PC release tool. Split verified Jetson hosts into one shared gzip prefix and small model tails."""
import argparse
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
import zlib


def identity(path):
  with path.open('rb') as stream:
    return {'size': path.stat().st_size, 'sha256': hashlib.file_digest(stream, 'sha256').hexdigest()}


def members(path):
  seen = set()
  with tarfile.open(path, 'r|gz') as archive:
    for member in archive:
      name = PurePosixPath(member.name)
      if (name.is_absolute() or '..' in name.parts or str(name) in seen or
          not (member.isfile() or member.isdir() or member.issym())):
        raise ValueError(f'Unsafe or duplicate member {name}')
      seen.add(str(name))
      data = archive.extractfile(member).read() if member.isfile() else b''
      yield member, data


def inventory(path):
  return {m.name: (m.mode, m.type, m.linkname, hashlib.sha256(b).digest()) for m, b in members(path)}


def record(member, data):
  return member.tobuf(format=tarfile.PAX_FORMAT) + data + bytes(-len(data) % tarfile.BLOCKSIZE)


def check_pv5_directories(entries):
  # A repack can bypass the full host exporter. Refuse to publish a host
  # which depends on the installer's umask to make its probe imports work.
  if 'tools/pv5_radar_labels/runtime/notices/provenance.json' not in entries:
    return
  parents = {p.as_posix() for name in entries for p in PurePosixPath(name).parents if p.parts}
  for name in sorted(parents):
    item = entries.get(name)
    if item is None or item[1] != tarfile.DIRTYPE or not item[0] & 0o001:
      raise ValueError(f'Missing or inaccessible PV5 host directory: {name}')


def split(inputs, output):
  """Each input is a complete audited tar.gz. Do not concatenate complete tar archives."""
  if len(inputs) < 2 or not all(re.fullmatch('[a-z0-9-]{1,48}', key) for key in inputs):
    raise ValueError('Need distinct host profiles')
  common = None
  for path in inputs.values():
    entries = inventory(path)
    check_pv5_directories(entries)
    common = entries if common is None else {k: v for k, v in common.items() if entries.get(k) == v}
  if not common or 'SOURCE_COMMIT' in common:
    raise ValueError('Missing common files or duplicate source identity')
  output.mkdir(parents=True, exist_ok=False)
  base = output / 'common.bin'
  # Copy a single gzip stream after flushing its dictionary. The CRC and length
  # still span the whole tar, including exactly one end marker in each tail.
  prefix = zlib.compressobj(level=5, wbits=31)
  with base.open('xb') as stream:
    for member, data in members(next(iter(inputs.values()))):
      if member.name in common:
        stream.write(prefix.compress(record(member, data)))
    stream.write(prefix.flush(zlib.Z_FULL_FLUSH))
  index = {'format': 1, 'common': identity(base), 'hosts': {}}
  results = {}
  for key, path in inputs.items():
    tail = output / (key + '.bin')
    compressor = prefix.copy()
    with tail.open('xb') as stream:
      for member, data in members(path):
        if member.name not in common:
          stream.write(compressor.compress(record(member, data)))
      stream.write(compressor.compress(bytes(2 * tarfile.BLOCKSIZE)))
      stream.write(compressor.flush())
    bundle = path.with_name('host.tar.gz')
    with bundle.open('xb') as dest:
      for part in (base, tail):
        with part.open('rb') as source:
          shutil.copyfileobj(source, dest)
    if inventory(bundle) != inventory(path):
      raise ValueError(f'Restored contents differ for {key}')
    results[key] = identity(bundle)
    index['hosts'][results[key]['sha256']] = {'name': key, **identity(tail)}
  if len(index['hosts']) != len(inputs):
    raise ValueError('Host digests must be unique')
  data = (json.dumps(index, sort_keys=True, indent=2) + '\n').encode()
  if len(data) > 65536:
    raise ValueError('Oversize host index')
  name = f'pv5-host-{len(data)}-{hashlib.sha256(data).hexdigest()}.json'
  (output / name).write_bytes(data)
  return name, results


if __name__ == '__main__':
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument('root', type=Path, help='One <profile>/input.tar.gz per approved host')
  parser.add_argument('output', type=Path, help='New directory for public release parts')
  args = parser.parse_args()
  sources = {p.parent.name: p for p in sorted(args.root.glob('*/input.tar.gz'))}
  filename, bundles = split(sources, args.output)
  print(json.dumps({'index': filename, 'bundles': bundles}, indent=2))
