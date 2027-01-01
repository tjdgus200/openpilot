def update_frames(parser, strings):
  """One batch loop for the Python fallback and the optional Cython extension."""
  pending: list = parser._updated_lists
  states: dict = parser.message_states
  seen: set = parser.seen_addresses
  bus = parser.bus
  values: list
  # Only lists populated by the previous update need clearing. Retain their
  # identity: vl_all aliases and consumers holding a list see the same clear.
  for values in pending:
    values.clear()
  pending.clear()

  updated_addrs: set = set()
  for entry in strings:
    t = entry[0]
    frames = entry[1]
    bus_empty = True
    for address, dat, src in frames:
      if src != bus:
        continue
      if parser.controls_ready:
        seen.add(address)
      bus_empty = False
      state = states.get(address)
      if state is None or len(dat) > 64:
        continue
      if state.parse(t, dat):
        if address not in updated_addrs:
          pending.extend(state.all_vals)
          updated_addrs.add(address)
        parser.dat[address] = bytes(dat)

        vl_addr = parser.vl[address]
        vl_all_addr = parser.vl_all[address]
        ts_addr = parser.ts_nanos[address]

        for i, sig in enumerate(state.signals):
          vl_addr[sig.name] = state.vals[i]
          vl_all_addr[sig.name] = state.all_vals[i]
          ts_addr[sig.name] = state.timestamps[-1]

    if not bus_empty:
      parser.last_nonempty_nanos = t

    parser._last_update_nanos = t

  return updated_addrs
