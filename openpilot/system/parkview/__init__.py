"""Private PV5 parking viewer."""


def main():
  # Manager preimports registered modules even when a process is disabled in
  # settings. Load HTTP, TLS and telemetry only in the configured child.
  from openpilot.system.parkview.server import main as serve
  serve()
