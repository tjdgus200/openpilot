"""Reconcile only reviewed PV5 USB profiles, never the mobile/eGPU boot pin."""
from openpilot.common import big_model_catalog as catalog, pv5_live_switch as live

GATE = 'pv5-jetson-install.json'
# Previous published PV5 profiles identify which same-model Park update
# the old receiver will accept. They never grant live-switch access.
PREVIOUS = {
  # PV5 AR lead release before the Jetlink boot update.
  '905f5a4e7a2aab37a78534bcf22651a814f69dc2': 'impala',
  'c969696a706f6eedd53ea2f5abfcce796d462061': 'n16',
  '13dcfd7a3755920f5466eb9024807d9351d33212': 'springbok',
  'c36cfae54df6e1a228f00ad3e5d16cb7e9fb1ed5': 'ctv3m',
  '7de0d88ee74147c097b2662df536586709694224': 'fairy-tale-v1-1',
  '4419d3591abaf912f7acc6d103121e68d70323a5': 'light-speed',
  '4ee2b75ef6e4c8df908da2b08c7ab81f0105dfa5': 'light-speed-2',
  '35eb90eba7b0af23580dffbd45ce96ee01fba75d': 'flip-flop',
  'f829bea3061141da20d171ecf98f28188e4bc7fb': 'n16-kr-v8',
  # PV5 AR resume release before the lead label update.
  'ae244faaca996ed6a363d90ce801e3eee818b154': 'impala',
  '91094a4e82a21c253cc57ef7d6eaafe662f3e1c9': 'n16',
  '5e0c34034232d1af4face8ecbb583952e12b1c2b': 'springbok',
  'cf7262ca988892d7394509be34c9fc5737281e16': 'ctv3m',
  '8f752521625ec20f4af559707efec82bfa9908f9': 'fairy-tale-v1-1',
  'e794dcbea913ba58f200eb21d0418c8098cfa021': 'light-speed',
  '9153e254940d430a8d04e00388fa6f8e165a3220': 'light-speed-2',
  'cd518f641d8faec126e305c54fb403444c3c9354': 'flip-flop',
  '968322e3c791b6fa4441bd555eca42026039adec': 'n16-kr-v8',
  # PV5 AR side gauges release before the resume update.
  '068645d2a5ca16aaabef21a853fa5d936ad3c4a0': 'impala',
  '8e5c5c947493573fcdfcd222b5603903e4719da0': 'n16',
  '261e76f713000e9347d9fadf80659c657eff5714': 'springbok',
  '81f88e4d7626ae0d3b4b210dec7df7b5ad9a4156': 'ctv3m',
  '949732cb6351b9a5079c134a79d2005a5e06560d': 'fairy-tale-v1-1',
  '3fb9a8ee07f6be4cfd5a7e6c6f444349f8b4bc74': 'light-speed',
  '572a4e05936df9bb2100c2424438a99cf64de8b7': 'light-speed-2',
  '88af2b7ed010c26282e7f91547cdb4cedf9d9a2b': 'flip-flop',
  'c79e64ac330d5e44376db240be36e1f8858d60d0': 'n16-kr-v8',
  # PV5 AR wide/quality release before the side gauges.
  '166f4fd8963b828091a42bf20d33023f9bd66668': 'impala',
  'be295de090edfab6f4a566dac1110c69db5bb5d7': 'n16',
  'a02bd6ada5475a275311ec18f733a3fcb601aab6': 'springbok',
  '15aca559081859f313918429cab75d375eb6b25f': 'ctv3m',
  'bbb8e311568f2ada0e633352529e1fea167c7b71': 'fairy-tale-v1-1',
  '54b1eb23776f1d8ddc89897150ca1252aa339b84': 'light-speed',
  '1e220e9e9d0c1216dfff938643cfc704770bfdb6': 'light-speed-2',
  '8faa3bcf50ca0d59c2779dddc75cb4458b019add': 'flip-flop',
  '032e118acbca79f47acd80cdcf459518c2e1408e': 'n16-kr-v8',
  # PV5 AR HEVC release before wide/quality support.
  'abcf89859a8a876c756265577367590325561d13': 'impala',
  '92dd6d2ede363fa3693e281dbe802a1b30cfc455': 'n16',
  '3304dedc7ed78f681ecf92628eca06b5fae227e4': 'springbok',
  'bb164da6ca05c99e77771170400f2439ecc462d1': 'ctv3m',
  '200c7c29f3103e27aaede08f5a1be35dfc6f0802': 'fairy-tale-v1-1',
  '7cd96908b58e78f628b99ac203194d859d04d1fc': 'light-speed',
  '18ab0bfeb6ed3bf665b7ed2c22c031abda0db3f4': 'light-speed-2',
  'f7a48d052b3b699fca9b95e223152e7b3fb0bbca': 'flip-flop',
  '8a2b1cc2112052a33449e79bd3c41d54c8a471e1': 'n16-kr-v8',
  # PV5 AR release before HEVC support.
  '56c08f73d993ae8a1485e8716456b6823de57608': 'impala',
  '308db38c9b812a6c3cdeb8b4ca0c27e45f3b9d92': 'n16',
  '5e4bdb7149aa83270006e5a1c863468ada486c79': 'springbok',
  '69f2e3b1ed47dbb174d96e279d0776df5e31cdfe': 'ctv3m',
  'f10bd11474c23fa5f8c6b932e77303cd6606fe9b': 'fairy-tale-v1-1',
  '64afaede6f361e8014c5b53a9c0e2928ed86ce88': 'light-speed',
  '7b301371303cc2380107213233dab62697266fc8': 'light-speed-2',
  '06d15466340d6e9d5426929f341180c98b33be02': 'flip-flop',
  '7dcb8aec080cf5a48939535d355c65022cb9ff14': 'n16-kr-v8',
  # Carrot 4.2.25 release before PV5 AR.
  '32759b1d4160442073cd7c1e45f250313bd3d42d': 'impala',
  'de2f285967e05a8a9073e07a6291068904d7a18d': 'n16',
  'cbb25d48f65f62f1d5053e04281194ffd744b171': 'springbok',
  '72c805b25ac91de3695141b96c51565cd1b3c566': 'ctv3m',
  '9e571da770d09111002e28d745ed566b2b5ed463': 'fairy-tale-v1-1',
  '71cb469f4a71f406b40cf19fbaf03856a356e63e': 'light-speed',
  'a6a0a816f6b14ee31b929a4344e5122144ecd287': 'light-speed-2',
  '378ee813b22518c1fe976ca43ce5c633dbabc0da': 'flip-flop',
  '6a831f9fcbc2f41b361f121a27746bdd12a0d40d': 'n16-kr-v8',
  # Park and HUD release before Carrot 4.2.25.
  'eb1711d3e9070cd101891c2198726f2be540e986': 'impala',
  '93d04856bd6d3d16e42791268f1a9aa8e31e0728': 'n16',
  'ce248dbfcbde419a7e38a7971baee417811fde1a': 'springbok',
  '0aeb889e8abc44d0b4f2a0a125884f0622a17425': 'ctv3m',
  '2969a3bff527079c2738ed2ca891ed6335511198': 'fairy-tale-v1-1',
  '96d145ea11b2bd73b7c4fd44024c095c3932c56d': 'light-speed',
  '70cc4ebe07cc764b105796081681a666d0f5e40e': 'light-speed-2',
  '112b944fa2dea5fcd11d70dab2bbe7360257228e': 'flip-flop',
  '5053bc698a10cca75ae7ca68e11eb666b0aa8e7a': 'n16-kr-v8',
  # SSD receiver release before the Park extraction fix.
  '11f546e4ca5b421275d633f9cc24534b866c0c6d': 'impala',
  'a4a1a2267909887d0d8cd9331b7cce46ce091dc9': 'n16',
  'f1831d759806c742a16d257c954fa4bce3b1fa0a': 'springbok',
  'd2edf7c5c0958323a884022e210320b746dda636': 'ctv3m',
  '1887361f90ea7153213245dc013fb25195d951ea': 'fairy-tale-v1-1',
  '65e9e60e69359e22a6d7fdfaa00d342d96c6433d': 'light-speed',
  '0fc88d63220781fdde26878465c995a96aae7a92': 'light-speed-2',
  'eca4d46de6e4815e1f2328a4db0bbc6f8dafe2e1': 'flip-flop',
  'e54a8fa48c29bc83d7d3c805e11b2669dd0c6354': 'n16-kr-v8',
  # Earlier PV5 release.
  '728270602ebfdd197aeb1e610f4bfa2c620e9be2': 'n16',
  '035c6027bec0fd1a69fae84bef015dfe7ef6cb45': 'flip-flop',
  '3ab50aa7789c756224fc38782f7b8f373efd7c34': 'ctv3m',
  '51b2e51ff501128a96c51e597c54c2832e51c2ec': 'light-speed',
  '2611dee998dc949da4aabca0cb405ced6168c7fe': 'light-speed-2',
  'a1b0581c12f9d5e73076a56a3aed9fdaa766854a': 'fairy-tale-v1-1',
  'd750c844af7cb2d1c77f2c20dc2d169cfcf893e7': 'n16-kr-v8',
  '45fe5fedf3a85891d022f7dda53108bf69e6209e': 'springbok',
  'f99fb500b62bcefe8e8cd2588383f6a7625b23f9': 'impala',
  # Unified B13 release (6fee43c4f9).
  '8b6a5ae42f13ba6ab1e126155c52485a1d0849aa': 'n16',
  '444198e85108821d66914a9adcd8ca79573c7f61': 'flip-flop',
  'acaac65311c2481166b5c66b66b801e7658a61ce': 'ctv3m',
  'ad3ce166616e42463f6c794ca41c02bcdfa9d369': 'light-speed',
  '6863692232684105416631c98f54aa92990338b4': 'light-speed-2',
  '8bfb1d969d29e592aebdfcb676b7caafe0a0b857': 'fairy-tale-v1-1',
  '2d00cb7352762d0ac3d7b264aef35c97c5b2809b': 'n16-kr-v8',
  'c6d7dde63826c26b52294617ecf7dfc37d531cff': 'springbok',
  '943e031ef62e8d51017b993db9f8b7779997a4dd': 'impala',
}


def verified(key):
  manifest = catalog.usb_release(key)
  if not manifest or live.pins().get(key) != (manifest['source_commit'], manifest['model']['sha256']):
    raise ValueError('PV5 profile changed during boot')
  return manifest


def gate_target(boot):
  """Return a validated target only for the exact unified PV5 release family."""
  if boot.get('delivery') != 'usb' or not live.Path('/TICI').is_file():
    return None
  key = live.desired()
  if key is None or boot != verified(catalog.effective_id()):
    return None
  return key


def identity(key):
  return dict(boot=catalog.boot_id(), base=catalog.effective_id(), profile=key, source_commit=live.pins()[key][0])


def remember(key):
  catalog.atomic_json(live.ROOT / GATE, identity(key))


def recovery(peer, boot):
  """Only offer the last selected model's matching upgrade to a previous host."""
  source = peer.get('carrot_source_commit')
  key = PREVIOUS.get(source) if isinstance(source, str) else None
  if (key and peer.get('carrot_internal_update_v1') is True and
      gate_target(boot) == key and key != catalog.effective_id()):
    return verified(key)
  return None


def bound(peer):
  if not live.Path('/TICI').is_file() or not (live.ROOT / live.HOST).is_file():
    return False
  key = live.host_id()
  return key != catalog.effective_id() and peer.get('carrot_source_commit') == live.pins()[key][0]


def bind(peer):
  """A saved pick cannot authorize an unknown, stock or older runtime.

  A selection may change again as the prior install finishes. Accept that
  profile only if this boot actually sent it, then use the normal live path.
  """
  if (peer.get('carrot_host') != 'jetson' or peer.get('carrot_internal_update_v1') is not True
      or not live.Path('/TICI').is_file() or live.local_override()):
    return False
  source = peer.get('carrot_source_commit')
  key = next((k for k, pin in live.pins().items() if pin[0] == source), None)
  if key is None or catalog.effective_id() not in live.pins() or not catalog.last_vehicle_is_pv5():
    return False
  if key == catalog.effective_id():
    if live.host_id() != key:
      catalog.atomic_json(live.ROOT / live.HOST, identity(key))
    return False  # Keep the ordinary same-model update checks.
  if key != live.host_id() and key != live.desired() and live.read(GATE) != identity(key):
    return False
  verified(key)
  if key != live.host_id():
    catalog.atomic_json(live.ROOT / live.HOST, identity(key))
  return True
