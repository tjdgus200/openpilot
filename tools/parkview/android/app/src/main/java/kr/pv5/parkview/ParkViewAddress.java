package kr.pv5.parkview;

import java.net.URI;
import java.util.Locale;

/** Strict origin allowlist shared by the Android UI and dependency-free PC checks. */
final class ParkViewAddress {
  private ParkViewAddress() {}

  static String parseOrigin(String input) {
    try {
      URI uri = new URI(input.trim());
      String host = uri.getHost();
      if (!"https".equalsIgnoreCase(uri.getScheme()) || host == null || uri.getRawUserInfo() != null || uri.getPort() != 8443)
        throw new IllegalArgumentException("HTTPS와 8443 포트를 사용하는 발급 주소를 입력하세요.");
      if (uri.getRawQuery() != null || uri.getRawFragment() != null ||
          (uri.getRawPath() != null && !uri.getRawPath().isEmpty() && !"/".equals(uri.getRawPath())))
        throw new IllegalArgumentException("포트 번호까지만 입력하세요. 연결 키는 브라우저에서 입력합니다.");

      host = host.toLowerCase(Locale.ROOT);
      if (!isPrivateIpv4(host) && !isTailnetName(host))
        throw new IllegalArgumentException("사설 IPv4 또는 소유자 tailnet .ts.net 주소만 사용할 수 있습니다.");
      return "https://" + host + ":8443";
    } catch (IllegalArgumentException e) { throw e; }
    catch (Exception e) { throw new IllegalArgumentException("주소 형식을 확인해 주세요."); }
  }

  private static boolean isTailnetName(String host) {
    return host.matches("[a-z0-9-]+(?:\\.[a-z0-9-]+)+\\.ts\\.net");
  }

  private static boolean isPrivateIpv4(String host) {
    String[] parts = host.split("\\.", -1);
    if (parts.length != 4) return false;
    int[] octets = new int[4];
    for (int i = 0; i < 4; i++) {
      if (parts[i].isEmpty() || (parts[i].length() > 1 && parts[i].charAt(0) == '0')) return false;
      int value = 0;
      for (int j = 0; j < parts[i].length(); j++) {
        char c = parts[i].charAt(j);
        if (c < '0' || c > '9') return false;
        value = value * 10 + (c - '0');
        if (value > 255) return false;
      }
      octets[i] = value;
    }
    int a = octets[0], b = octets[1];
    return a == 10 || (a == 172 && b >= 16 && b <= 31) ||
        (a == 192 && b == 168) || (a == 100 && b >= 64 && b <= 127);
  }
}
