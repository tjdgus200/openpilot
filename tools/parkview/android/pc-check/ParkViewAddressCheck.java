package kr.pv5.parkview;

/** Standalone allowlist regression: javac -d out <app sources> <this file>; java -cp out kr.pv5.parkview.ParkViewAddressCheck */
public final class ParkViewAddressCheck {
  private static int checks;
  public static void main(String[] args) {
    accept("https://10.0.0.1:8443", "https://10.0.0.1:8443");
    accept("https://172.16.0.1:8443/", "https://172.16.0.1:8443");
    accept("https://172.31.255.254:8443", "https://172.31.255.254:8443");
    reject("https://172.15.255.255:8443");
    reject("https://172.32.0.1:8443");
    accept("https://192.168.1.9:8443", "https://192.168.1.9:8443");
    accept("https://100.64.0.1:8443", "https://100.64.0.1:8443");
    accept("https://100.127.255.254:8443", "https://100.127.255.254:8443");
    reject("https://100.63.255.255:8443");
    reject("https://100.128.0.1:8443");
    accept("https://park.car.ts.net:8443", "https://park.car.ts.net:8443");
    reject("https://example.com:8443");
    reject("http://10.0.0.1:8443");
    reject("https://10.0.0.1");
    reject("https://10.0.0.1:8444");
    reject("https://user@10.0.0.1:8443");
    reject("https://10.0.0.1:8443.evil.example");
    reject("https://10.0.0.1:8443/#key=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA");
    reject("https://10.0.0.1:8443/?next=https://evil.example");
    reject("https://010.0.0.1:8443");
    reject("https://0x0a.0.0.1:8443");
    reject("https://10.0.0.1:8443@evil.example");
    reject("https://[::ffff:10.0.0.1]:8443");
    reject("https://park..ts.net:8443");
    System.out.println("PASS: " + checks + " origin validation cases");
  }
  private static void accept(String input, String expected) {
    String actual = ParkViewAddress.parseOrigin(input);
    if (!expected.equals(actual)) throw new AssertionError(input + " normalized to " + actual);
    checks++;
  }
  private static void reject(String input) {
    try { ParkViewAddress.parseOrigin(input); }
    catch (IllegalArgumentException expected) { checks++; return; }
    throw new AssertionError("unexpectedly accepted: " + input);
  }
}
