package kr.pv5.parkview;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.InterfaceAddress;
import java.net.NetworkInterface;
import java.net.SocketTimeoutException;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.security.KeyStoreException;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Enumeration;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.Callable;
import java.util.concurrent.CompletionService;
import java.util.concurrent.ExecutorCompletionService;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;
import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocketFactory;
import javax.net.ssl.TrustManagerFactory;
import javax.net.ssl.X509TrustManager;

/**
 * Native transport for the PV5 private parking viewer. All methods perform bounded synchronous
 * I/O; call them from a worker thread, never the Android main thread. The only network discovery
 * is the parking service's narrow UDP locator protocol. A locator is never trusted until the
 * provisioned CA validates TLS and the platform's normal IP-SAN hostname check succeeds.
 */
public final class HotspotClient {
  public static final class RegistrationExpiredException extends IOException {
    RegistrationExpiredException() { super("차량 등록이 만료되었거나 해제되었습니다. 다시 등록해 주세요."); }
  }
  public static final class AudioUnsupportedException extends IOException {
    AudioUnsupportedException() { super("차량 서버가 차내 오디오를 지원하지 않습니다."); }
  }
  private static final class AudioCancelledException extends IOException {
    AudioCancelledException() { super("차내 오디오 요청이 취소되었습니다."); }
  }
  private static final String PREFS = "pv5_park_secure_v1";
  private static final String BLOB_KEY = "sealed";
  private static final String REGISTERED_MARKER = "registered";
  private static final String ANDROID_KEY_ALIAS = "pv5_park_aes_gcm_v1";
  private static final String AAD = "kr.pv5.parkview/secure-state/v1";
  private static final int DISCOVERY_PORT = 38448;
  private static final int LOCATOR_PORT = 38449;
  private static final int HTTPS_PORT = 8443;
  private static final int BEACON_WINDOW_MS = 6500;
  private static final int MAX_CA_DER = 8192;
  private static final int MAX_AUDIO_BYTES = 1600;
  private static final long DISCOVERY_MS = 3000;
  private static final Pattern TOKEN = Pattern.compile("[A-Za-z0-9_-]{43}");
  private static final Pattern VEHICLE = Pattern.compile("[0-9a-f]{32}");
  private static final Pattern COOKIE = Pattern.compile("(?:^|;\\s*)__Host-pv5park=([A-Za-z0-9_-]{43})(?:;|$)");

  private final Context context;
  private final SharedPreferences prefs;
  private final Object lock = new Object();
  private final Object audioLock = new Object();
  private long audioSessionId;
  private HttpsURLConnection activeAudioConnection;
  private JSONObject state;
  private X509Certificate caCertificate;
  private SSLSocketFactory sslSocketFactory;
  private String origin;
  private String sessionCookie;
  private Candidate pendingCandidate;

  public HotspotClient(Context context) {
    this.context = context.getApplicationContext();
    this.prefs = this.context.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
  }

  /** True when a provisioned CA and a durable refresh credential are available. */
  public boolean isRegistered() {
    // UI-safe, non-secret metadata. Credential decryption is deferred to the worker API calls.
    return prefs.getBoolean(REGISTERED_MARKER, false) && prefs.contains(BLOB_KEY);
  }

  /** Find and persist the single reviewed hotspot candidate; returns its CA fingerprint. */
  public String findRegistration() throws IOException {
    synchronized (lock) {
      JSONObject saved = readState();
      if (prefs.getBoolean(REGISTERED_MARKER, false) && saved != null &&
          saved.has("refresh") && !"review".equals(saved.optString("phase")))
        throw new IOException("이미 차량에 등록된 기기입니다.");
      if (saved != null && "review".equals(saved.optString("phase")) && saved.has("refresh"))
        return fingerprint(Base64.decode(saved.optString("ca"), Base64.DEFAULT));
      if (saved != null && "review".equals(saved.optString("phase"))) clearPendingReview();
      if (saved != null && (saved.has("bootstrap") || saved.has("refresh")))
        throw new IOException("기존 등록 정보를 먼저 완료하거나 해제해 주세요.");
      Candidate candidate = receiveOffer();
      pendingCandidate = candidate;
      return fingerprint(candidate.caDer);
    }
  }

  /** Commit only the exact candidate most recently persisted by findRegistration(). */
  public void confirmRegistration(String fingerprint) throws IOException {
    synchronized (lock) {
      JSONObject saved = readState();
      if (saved != null && "review".equals(saved.optString("phase")) && saved.has("refresh")) {
        String expected = fingerprint(Base64.decode(saved.optString("ca"), Base64.DEFAULT));
        if (fingerprint == null || !expected.equals(fingerprint))
          throw new IOException("차량 지문이 일치하지 않습니다.");
        claimAndFinish(saved, retryClaimHost(saved));
        return;
      }
      Candidate candidate = pendingCandidate;
      if (candidate == null)
        throw new IOException("검토 중인 차량이 없습니다. 차량 검색을 다시 해 주세요.");
      String expected = fingerprint(candidate.caDer);
      if (fingerprint == null || !expected.equals(fingerprint))
        throw new IOException("차량 지문이 일치하지 않습니다.");
      saved = new JSONObject();
      try {
        saved.put("phase", "review");
        saved.put("vehicle", candidate.vehicle);
        saved.put("ca", Base64.encodeToString(candidate.caDer, Base64.NO_WRAP));
        saved.put("lastHost", candidate.host);
        saved.put("refresh", randomToken());
        sealState(saved); // Durable before the first request; retries use the same credential.
      } catch (Exception e) { throw new IOException("등록 자격 증명을 안전하게 저장하지 못했습니다."); }
      String host = saved.optString("lastHost", "");
      if (!isPrivateAddress(host)) throw new IOException("검토한 차량 주소가 올바르지 않습니다.");
      pendingCandidate = null;
      claimAndFinish(saved, host);
    }
  }

  private void claimAndFinish(JSONObject saved, String host) throws IOException {
    try { tlsProbe(host, saved, 2500); }
    catch (IOException e) { throw new IOException("검토한 차량의 TLS 인증과 IP 주소를 확인할 수 없습니다.", e); }
    JSONObject payload = new JSONObject();
    try { payload.put("vehicle", saved.getString("vehicle")); payload.put("refresh", saved.getString("refresh")); }
    catch (Exception e) { throw new IOException("등록 요청을 만들지 못했습니다."); }
    Response response = request(host, "POST", "/api/mobile/claim", payload.toString(), null, 3500);
    if (response.code == 401 || response.code == 409) {
      clearPendingReview();
      throw httpError("휴대폰 등록", response.code);
    }
    if (response.code != 200) throw httpError("휴대폰 등록", response.code);
    try {
      if (!new JSONObject(new String(response.body, StandardCharsets.UTF_8)).optBoolean("paired", false))
        throw new IOException("차량이 등록을 확인하지 않았습니다.");
    } catch (IOException e) { throw e; }
    catch (Exception e) { throw new IOException("차량 등록 응답을 확인할 수 없습니다."); }
    try { saved.put("phase", "claimed"); sealState(saved); }
    catch (Exception e) { throw new IOException("등록 완료 상태를 저장하지 못했습니다."); }
    connect();
  }

  private void clearPendingReview() {
    pendingCandidate = null;
    state = null; caCertificate = null; sslSocketFactory = null;
    prefs.edit().remove(BLOB_KEY).remove(REGISTERED_MARKER).commit();
  }

  private String retryClaimHost(JSONObject saved) throws IOException {
    String previous = saved.optString("lastHost", "");
    // Prefer the legacy vehicle-specific locator so a DHCP change is followed without trusting
    // a stale address. Every result is still pinned to this saved CA and checked for IP SAN.
    List<String> candidates = discover(saved.optString("vehicle", ""));
    for (String host : candidates) {
      try {
        tlsProbe(host, saved, 2200);
        saved.put("lastHost", host);
        sealState(saved);
        return host;
      } catch (IOException ignored) { }
      catch (Exception e) { throw new IOException("차량 주소를 저장하지 못했습니다."); }
    }
    if (isPrivateAddress(previous)) {
      try { tlsProbe(previous, saved, 1800); return previous; }
      catch (IOException ignored) { }
    }
    throw new IOException("같은 차량을 다시 찾지 못했습니다. 핫스팟 연결 후 다시 시도해 주세요.");
  }

  private Candidate receiveOffer() throws IOException {
    DatagramSocket socket = null;
    Candidate found = null;
    boolean malformed = false;
    long deadline = android.os.SystemClock.elapsedRealtime() + BEACON_WINDOW_MS;
    try {
      socket = new DatagramSocket(null);
      socket.setReuseAddress(true);
      socket.bind(new java.net.InetSocketAddress(LOCATOR_PORT));
      socket.setSoTimeout(250);
      byte[] buffer = new byte[14000];
      while (android.os.SystemClock.elapsedRealtime() < deadline) {
        DatagramPacket packet = new DatagramPacket(buffer, buffer.length);
        try { socket.receive(packet); } catch (SocketTimeoutException ignored) { continue; }
        String host = ipv4(packet.getAddress());
        if (!isPrivateUnicast(packet.getAddress(), host)) continue;
        String line = new String(packet.getData(), packet.getOffset(), packet.getLength(), StandardCharsets.US_ASCII);
        if (!line.startsWith("PV5-PARK/2")) continue;
        try {
          String[] fields = line.split(" ", -1);
          if (fields.length != 5 || !fields[0].equals("PV5-PARK/2") || !fields[1].equals("OFFER") ||
              !VEHICLE.matcher(fields[2]).matches() || !fields[4].equals(Integer.toString(HTTPS_PORT)) ||
              fields[3].length() > 12000) throw new Exception();
          byte[] der = Base64.decode(fields[3], Base64.DEFAULT);
          if (der.length < 128 || der.length > MAX_CA_DER ||
              !Base64.encodeToString(der, Base64.NO_WRAP).equals(fields[3])) throw new Exception();
          X509Certificate cert = (X509Certificate) CertificateFactory.getInstance("X.509")
              .generateCertificate(new java.io.ByteArrayInputStream(der));
          if (cert.getBasicConstraints() < 0 || !MessageDigest.isEqual(cert.getEncoded(), der)) throw new Exception();
          cert.checkValidity();
          Candidate current = new Candidate(fields[2], der, host);
          if (found != null && (!found.vehicle.equals(current.vehicle) ||
              !MessageDigest.isEqual(found.caDer, current.caDer))) throw new IOException("여러 차량이 검색되었습니다. 한 대만 핫스팟에 연결해 주세요.");
          if (found == null) found = current;
        } catch (IOException e) { throw e; }
        catch (Exception e) { malformed = true; }
      }
    } catch (IOException e) { throw e; }
    finally { if (socket != null) socket.close(); }
    if (malformed) throw new IOException("차량 검색 응답 형식이 올바르지 않습니다.");
    if (found == null) throw new IOException("같은 Wi-Fi 핫스팟에서 PV5를 찾지 못했습니다.");
    // Candidate CA is not trusted merely because it arrived in a beacon. Enforce the platform's
    // normal certificate chain and IP-SAN hostname verification before presenting its fingerprint.
    JSONObject pin = new JSONObject();
    try { pin.put("ca", Base64.encodeToString(found.caDer, Base64.NO_WRAP)); }
    catch (Exception e) { throw new IOException("차량 인증서를 준비하지 못했습니다."); }
    tlsProbe(found.host, pin, 2500);
    return found;
  }

  private static String fingerprint(byte[] der) throws IOException {
    try {
      byte[] digest = MessageDigest.getInstance("SHA-256").digest(der);
      char[] hex = "0123456789ABCDEF".toCharArray();
      StringBuilder out = new StringBuilder(14);
      for (int i = 0; i < 6; i++) { if (i == 2 || i == 4) out.append('-'); out.append(hex[(digest[i] >> 4) & 15]).append(hex[digest[i] & 15]); }
      return out.toString();
    } catch (Exception e) { throw new IOException("차량 지문을 계산하지 못했습니다."); }
  }

  private static final class Candidate {
    final String vehicle, host; final byte[] caDer;
    Candidate(String vehicle, byte[] caDer, String host) { this.vehicle = vehicle; this.caDer = caDer.clone(); this.host = host; }
  }

  /**
   * Import and redeem the single-use registration JSON from a trusted local file. The credential
   * and a stable, client-generated refresh token are sealed before the first network request, so
   * retrying after a lost response uses the same idempotency pair.
   */
  public void enroll(byte[] registrationFile) throws IOException {
    if (registrationFile == null || registrationFile.length == 0 || registrationFile.length > 16384)
      throw new IOException("등록 파일을 읽을 수 없습니다.");
    synchronized (lock) {
      JSONObject saved = readState();
      if (saved != null && saved.has("refresh") && !saved.has("bootstrap"))
        throw new IOException("이미 이 차량에 등록되어 있습니다.");
      if (saved == null || !saved.has("bootstrap")) {
        JSONObject registration = parseRegistration(registrationFile);
        try {
          registration.put("bootstrap", registration.getString("key"));
          registration.remove("key");
          registration.put("refresh", randomToken());
          registration.remove("version");
          sealState(registration);
          saved = registration;
        } catch (Exception e) {
          throw new IOException("등록 파일을 안전하게 저장하지 못했습니다.");
        }
      } else {
        // A pending enrollment cannot be replaced by a second file: retain the original idempotency
        // credential until the server confirms it, avoiding accidental consumption of another key.
        JSONObject incoming = parseRegistration(registrationFile);
        if (!saved.optString("vehicle").equals(incoming.optString("vehicle")) ||
            !saved.optString("bootstrap").equals(incoming.optString("key")))
          throw new IOException("이전에 시작한 등록을 먼저 완료해 주세요.");
      }
      JSONObject payload = new JSONObject();
      try {
        payload.put("key", saved.getString("bootstrap"));
        payload.put("refresh", saved.getString("refresh"));
      } catch (Exception e) { throw new IOException("등록 정보를 읽지 못했습니다."); }
      String host = findServer(saved, true);
      Response response = request(host, "POST", "/api/mobile/enroll", payload.toString(), null, 2500);
      if (response.code != 200) throw httpError("차량 등록", response.code);
      try {
        JSONObject result = new JSONObject(new String(response.body, StandardCharsets.UTF_8));
        if (!result.optBoolean("paired", false)) throw new IOException("차량이 등록을 확인하지 않았습니다.");
        saved.remove("bootstrap");
        saved.put("lastHost", host);
        sealState(saved);
        prefs.edit().putBoolean(REGISTERED_MARKER, true).commit();
      } catch (IOException e) { throw e; }
      catch (Exception e) { throw new IOException("차량 등록 응답을 확인할 수 없습니다."); }
    }
  }

  /** Discover the private car, perform TLS validation, and create an authenticated session. */
  public void connect() throws IOException {
    synchronized (lock) {
      JSONObject saved = requireState();
      if ("review".equals(saved.optString("phase")))
        throw new IOException("차량 지문을 확인하고 등록을 확정해 주세요.");
      String host = findServer(saved, false);
      if (saved.has("bootstrap")) {
        JSONObject enrollment = new JSONObject();
        try {
          enrollment.put("key", saved.getString("bootstrap"));
          enrollment.put("refresh", saved.getString("refresh"));
        } catch (Exception e) { throw new IOException("등록 정보를 읽지 못했습니다."); }
        Response enrolled = request(host, "POST", "/api/mobile/enroll", enrollment.toString(), null, 2500);
        if (enrolled.code != 200) throw httpError("차량 등록", enrolled.code);
        try {
          if (!new JSONObject(new String(enrolled.body, StandardCharsets.UTF_8)).optBoolean("paired", false))
            throw new IOException("차량이 등록을 확인하지 않았습니다.");
          saved.remove("bootstrap");
          saved.put("lastHost", host);
          sealState(saved);
          prefs.edit().putBoolean(REGISTERED_MARKER, true).commit();
        } catch (IOException e) { throw e; }
        catch (Exception e) { throw new IOException("차량 등록 응답을 확인할 수 없습니다."); }
      }
      Response response = request(host, "POST", "/api/mobile/session", json("refresh", saved.optString("refresh")), null, 2500);
      if (response.code != 200) {
        sessionCookie = null;
        if (response.code == 401) throw new RegistrationExpiredException();
        throw httpError("차량 로그인", response.code);
      }
      String setCookie = response.setCookie;
      Matcher matcher = setCookie == null ? null : COOKIE.matcher(setCookie);
      if (matcher == null || !matcher.find()) throw new IOException("차량 로그인 쿠키가 올바르지 않습니다.");
      sessionCookie = matcher.group(1);
      origin = "https://" + host + ":" + HTTPS_PORT;
      try { saved.put("lastHost", host); }
      catch (Exception e) { throw new IOException("차량 주소를 저장하지 못했습니다."); }
      sealState(saved);
    }
  }

  public JSONObject status(boolean details) throws IOException {
    return withSession(() -> {
      Response r = request(currentHost(), "GET", "/api/status" + (details ? "?details=1" : ""), null, sessionCookie, 2500);
      requireCode(r, 200, "상태 조회");
      try { return new JSONObject(new String(r.body, StandardCharsets.UTF_8)); }
      catch (Exception e) { throw new IOException("차량 상태 응답을 읽지 못했습니다."); }
    });
  }

  static final class TripUnavailableException extends IOException {
    TripUnavailableException(String message) { super(message); }
  }

  JSONObject trips() throws IOException {
    synchronized (lock) {
      if (sessionCookie == null) throw new IOException("주차 연결을 확인해 주세요.");
      Response r = request(currentHost(), "GET", "/api/mobile/trips", null, sessionCookie, 11500,
          null, 0, "application/json", 128 * 1024, 13000);
      if (r.code == 404) throw new TripUnavailableException("콤마에 주행 기록을 지원하는 버전이 필요합니다.");
      if (r.code == 429) throw new TripUnavailableException("3초 후 새로고침해 주세요.");
      if (r.code != 200) throw new IOException("주차와 연결 상태를 확인한 뒤 다시 시도해 주세요.");
      try {
        JSONObject result = new JSONObject(new String(r.body, StandardCharsets.UTF_8));
        if (result.optJSONArray("trips") != null) return result;
      } catch (org.json.JSONException ignored) {}
      throw new IOException("주행 기록을 읽을 수 없습니다.");
    }
  }

  /** Use the current authenticated vehicle session for the complete user-initiated transfer. */
  java.io.File downloadUpdate() throws IOException {
    synchronized (lock) {
      if (sessionCookie == null) throw new IOException("차량 연결이 준비되지 않았습니다.");
      String host = currentHost();
      String cookie = sessionCookie;
      requireParkedForUpdate(host, cookie);
      Response metadata = request(host, "GET", "/api/mobile/update", null, cookie, 2500,
          null, 0, "application/json", 4096, 10000);
      if (metadata.code == 204) return null;
      if (metadata.code == 404) throw new IOException("차량 서버에 앱 업데이트가 준비되어 있지 않습니다.");
      requireCode(metadata, 200, "앱 업데이트 확인");
      JSONObject json;
      try { json = new JSONObject(new String(metadata.body, StandardCharsets.UTF_8)); }
      catch (Exception e) { throw new IOException("앱 업데이트 정보를 읽을 수 없습니다."); }
      AppUpdate update = AppUpdate.parse(json);
      long installed = AppUpdate.installedVersion(context);
      if (update.versionCode == installed) return null;
      if (update.versionCode < installed) throw new IOException("차량에 현재 앱보다 오래된 버전이 있습니다.");
      Response download = request(host, "GET", "/api/mobile/update.apk", null, cookie, 4000,
          null, 0, UpdateApkProvider.MIME, update.size, 20000);
      requireCode(download, 200, "앱 업데이트 다운로드");
      requireParkedForUpdate(host, cookie);
      return update.verifyAndStage(context, download.body);
    }
  }

  private void requireParkedForUpdate(String host, String cookie) throws IOException {
    Response status = request(host, "GET", "/api/status", null, cookie, 2500,
        null, 0, "application/json", 32768, 10000);
    requireCode(status, 200, "차량 상태 확인");
    JSONObject data;
    try { data = new JSONObject(new String(status.body, StandardCharsets.UTF_8)); }
    catch (Exception e) { throw new IOException("차량 상태 응답을 읽지 못했습니다."); }
    if (!data.optBoolean("parked", false)) throw new IOException("주차 상태에서만 앱을 업데이트할 수 있습니다.");
  }

  public String start(String camera) throws IOException {
    if (!"road".equals(camera) && !"driver".equals(camera) && !"wide".equals(camera)) throw new IllegalArgumentException("camera must be road, wide, or driver");
    return withSession(() -> {
      Response r = request(currentHost(), "POST", "/api/view", json("camera", camera), sessionCookie, 2500);
      requireCode(r, 200, "카메라 시작");
      try {
        String view = new JSONObject(new String(r.body, StandardCharsets.UTF_8)).getString("view");
        if (!view.matches("[A-Za-z0-9_-]{16,128}")) throw new IOException("차량에서 잘못된 뷰 토큰을 받았습니다.");
        return view;
      } catch (IOException e) { throw e; }
      catch (Exception e) { throw new IOException("카메라 시작 응답을 읽지 못했습니다."); }
    });
  }

  /** Returns null for HTTP 204 while a frame is warming. */
  public byte[] frame(String view) throws IOException {
    requireView(view);
    return withSession(() -> {
      Response r = request(currentHost(), "GET", "/api/frame?view=" + view, null, sessionCookie, 2500);
      if (r.code == 204) return null;
      requireCode(r, 200, "영상 프레임");
      if (r.body.length == 0 || r.body.length > 4 * 1024 * 1024) throw new IOException("영상 프레임 크기가 올바르지 않습니다.");
      return r.body;
    });
  }

  /** Open one cancellable audio polling session; audio requests never hold the shared session lock. */
  public long openAudioSession() {
    synchronized (audioLock) { return ++audioSessionId; }
  }

  public void cancelAudioSession(long id) {
    HttpsURLConnection connection = null;
    synchronized (audioLock) {
      if (id == audioSessionId) {
        audioSessionId++;
        connection = activeAudioConnection;
        activeAudioConnection = null;
      }
    }
    if (connection != null) connection.disconnect();
  }

  /** One fresh 50 ms PCM chunk; null means the authenticated endpoint is warming (204). */
  public byte[] audio(String view, long audioId) throws IOException {
    requireView(view);
    String host, cookie;
    JSONObject registration;
    SSLSocketFactory audioFactory;
    synchronized (lock) {
      if (sessionCookie == null) throw new IOException("차량 연결이 준비되지 않았습니다.");
      host = currentHost();
      cookie = sessionCookie;
      try { registration = new JSONObject(requireState().toString()); }
      catch (Exception e) { throw new IOException("차량 등록 정보를 확인할 수 없습니다."); }
      audioFactory = tlsFor(registration);
    }
    Response response = request(host, "GET", "/api/audio?view=" + view, null, cookie, 1000,
                                audioFactory, audioId);
    if (response.code == 204) return null;
    if (response.code == 404) throw new AudioUnsupportedException();
    requireCode(response, 200, "차내 오디오");
    if (response.contentType == null || !"application/octet-stream".equalsIgnoreCase(response.contentType.split(";", 2)[0].trim()))
      throw new IOException("차내 오디오 형식이 올바르지 않습니다.");
    if (response.body.length == 0 || response.body.length > MAX_AUDIO_BYTES || (response.body.length & 1) != 0)
      throw new IOException("차내 오디오 청크 크기가 올바르지 않습니다.");
    return response.body;
  }

  public void stop(String view) throws IOException {
    requireView(view);
    withSession(() -> {
      Response r = request(currentHost(), "POST", "/api/stop", json("view", view), sessionCookie, 2000);
      requireCode(r, 204, "카메라 종료");
      return null;
    });
  }

  /** Forget credentials, cached locator, and in-memory session. */
  public void forget() {
    synchronized (lock) {
      sessionCookie = null;
      origin = null;
      state = null;
      caCertificate = null;
      sslSocketFactory = null;
      prefs.edit().remove(BLOB_KEY).remove(REGISTERED_MARKER).commit();
    }
  }

  private interface IoCall<T> { T run() throws IOException; }
  private <T> T withSession(IoCall<T> operation) throws IOException {
    synchronized (lock) {
      if (sessionCookie == null) connect();
      try { return operation.run(); }
      catch (IOException first) {
        if (!isAuthFailure(first)) throw first;
        sessionCookie = null;
        connect();
        return operation.run();
      }
    }
  }

  private String currentHost() throws IOException {
    if (origin == null) throw new IOException("차량 연결이 준비되지 않았습니다.");
    return origin.substring("https://".length(), origin.length() - (":" + HTTPS_PORT).length());
  }

  private JSONObject requireState() throws IOException {
    JSONObject s = readState();
    if (s == null || !s.has("vehicle") || !s.has("ca") || !s.has("refresh"))
      throw new IOException("먼저 차량에서 받은 등록 파일을 가져오세요.");
    return s;
  }

  private JSONObject readState() throws IOException {
    if (state != null) return state;
    String stored = prefs.getString(BLOB_KEY, null);
    if (stored == null) return null;
    try {
      byte[] blob = Base64.decode(stored, Base64.NO_WRAP);
      if (blob.length < 29 || blob.length > 32768) throw new IOException();
      byte[] iv = new byte[12];
      System.arraycopy(blob, 0, iv, 0, iv.length);
      byte[] encrypted = new byte[blob.length - iv.length];
      System.arraycopy(blob, iv.length, encrypted, 0, encrypted.length);
      Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
      cipher.init(Cipher.DECRYPT_MODE, getEncryptionKey(), new GCMParameterSpec(128, iv));
      cipher.updateAAD(AAD.getBytes(StandardCharsets.UTF_8));
      state = new JSONObject(new String(cipher.doFinal(encrypted), StandardCharsets.UTF_8));
      return state;
    } catch (Exception e) { throw new IOException("저장된 차량 등록 정보를 복호화할 수 없습니다. 다시 등록해 주세요."); }
  }

  private void sealState(JSONObject value) throws IOException {
    try {
      Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
      cipher.init(Cipher.ENCRYPT_MODE, getEncryptionKey());
      cipher.updateAAD(AAD.getBytes(StandardCharsets.UTF_8));
      byte[] iv = cipher.getIV();
      byte[] encrypted = cipher.doFinal(value.toString().getBytes(StandardCharsets.UTF_8));
      byte[] blob = new byte[iv.length + encrypted.length];
      System.arraycopy(iv, 0, blob, 0, iv.length);
      System.arraycopy(encrypted, 0, blob, iv.length, encrypted.length);
      if (!prefs.edit().putString(BLOB_KEY, Base64.encodeToString(blob, Base64.NO_WRAP)).commit())
        throw new IOException("차량 등록 정보를 저장하지 못했습니다.");
      // Presence only: this lets the UI resume an interrupted enrollment after process death.
      // The credential itself remains only inside the authenticated AES-GCM blob.
      boolean registered = value.has("bootstrap") || "claimed".equals(value.optString("phase")) ||
          (!value.has("phase") && value.has("refresh"));
      if (!prefs.edit().putBoolean(REGISTERED_MARKER, registered).commit())
        throw new IOException("차량 등록 상태를 저장하지 못했습니다.");
      state = value;
    } catch (IOException e) { throw e; }
    catch (Exception e) { throw new IOException("차량 등록 정보를 안전하게 저장하지 못했습니다."); }
  }

  private SecretKey getEncryptionKey() throws Exception {
    KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
    ks.load(null);
    if (ks.containsAlias(ANDROID_KEY_ALIAS)) return (SecretKey) ks.getKey(ANDROID_KEY_ALIAS, null);
    KeyGenerator generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
    generator.init(new KeyGenParameterSpec.Builder(ANDROID_KEY_ALIAS,
        KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
        .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
        .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
        .setRandomizedEncryptionRequired(true).build());
    return generator.generateKey();
  }

  private JSONObject parseRegistration(byte[] bytes) throws IOException {
    try {
      JSONObject obj = new JSONObject(new String(bytes, StandardCharsets.UTF_8));
      if (obj.length() != 4 || obj.optInt("version", -1) != 1) throw new Exception();
      String vehicle = obj.getString("vehicle"), ca = obj.getString("ca"), key = obj.getString("key");
      if (!VEHICLE.matcher(vehicle).matches() || !TOKEN.matcher(key).matches()) throw new Exception();
      byte[] der = Base64.decode(ca, Base64.DEFAULT);
      if (der.length < 128 || der.length > 16384) throw new Exception();
      X509Certificate cert = (X509Certificate) CertificateFactory.getInstance("X.509").generateCertificate(new java.io.ByteArrayInputStream(der));
      if (cert.getBasicConstraints() < 0) throw new Exception();
      // Validate currently valid CA certificate, and insist registration has one DER cert only.
      cert.checkValidity();
      caCertificate = cert;
      sslSocketFactory = buildTls(cert).getSocketFactory();
      obj.put("ca", Base64.encodeToString(cert.getEncoded(), Base64.NO_WRAP));
      return obj;
    } catch (Exception e) { throw new IOException("등록 파일 형식이나 CA 인증서가 올바르지 않습니다."); }
  }

  private SSLSocketFactory tlsFor(JSONObject s) throws IOException {
    try {
      byte[] der = Base64.decode(s.getString("ca"), Base64.DEFAULT);
      if (sslSocketFactory != null && caCertificate != null && MessageDigest.isEqual(caCertificate.getEncoded(), der)) return sslSocketFactory;
      X509Certificate cert = (X509Certificate) CertificateFactory.getInstance("X.509").generateCertificate(new java.io.ByteArrayInputStream(der));
      if (cert.getBasicConstraints() < 0) throw new Exception();
      cert.checkValidity();
      sslSocketFactory = buildTls(cert).getSocketFactory();
      caCertificate = cert;
      return sslSocketFactory;
    } catch (Exception e) { throw new IOException("저장된 CA 인증서를 확인할 수 없습니다. 다시 등록해 주세요."); }
  }

  private SSLContext buildTls(X509Certificate ca) throws Exception {
    KeyStore trust = KeyStore.getInstance(KeyStore.getDefaultType());
    trust.load(null, null);
    trust.setCertificateEntry("pv5-provisioned-ca", ca);
    TrustManagerFactory tmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
    tmf.init(trust);
    SSLContext context = SSLContext.getInstance("TLS");
    context.init(null, tmf.getTrustManagers(), new SecureRandom());
    return context;
  }

  private String findServer(JSONObject s, boolean allowDiscoveryAfterCache) throws IOException {
    String previous = s.optString("lastHost", "");
    if (!previous.isEmpty() && isPrivateAddress(previous)) {
      try {
        // Cache is only a speed hint. A valid private CA chain and matching IP SAN are mandatory.
        tlsProbe(previous, s, 700);
        return previous;
      } catch (IOException ignored) { }
    }
    if (!allowDiscoveryAfterCache && previous.isEmpty()) { /* perform full discovery below */ }
    List<String> candidates = discover(s.optString("vehicle", ""));
    if (candidates.isEmpty()) throw new IOException("같은 Wi-Fi 핫스팟에서 PV5를 찾지 못했습니다.");
    ExecutorService pool = Executors.newFixedThreadPool(Math.min(4, candidates.size()));
    CompletionService<String> checks = new ExecutorCompletionService<>(pool);
    try {
      for (String candidate : candidates) checks.submit(() -> { tlsProbe(candidate, s, 900); return candidate; });
      long end = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(1200);
      for (int i = 0; i < candidates.size(); i++) {
        long remaining = end - System.nanoTime();
        if (remaining <= 0) break;
        Future<String> done = checks.poll(remaining, TimeUnit.NANOSECONDS);
        if (done == null) break;
        try { return done.get(); }
        catch (ExecutionException ignored) { /* Keep evaluating other concurrent locators. */ }
      }
    } catch (InterruptedException e) {
      Thread.currentThread().interrupt();
      throw new IOException("차량 검색이 취소되었습니다.");
    } finally { pool.shutdownNow(); }
    throw new IOException("차량 응답을 찾았지만 인증서와 주소를 확인하지 못했습니다.");
  }

  private void tlsProbe(String host, JSONObject s, int timeout) throws IOException {
    HttpsURLConnection c = null;
    try {
      c = (HttpsURLConnection) new URL("https://" + host + ":" + HTTPS_PORT + "/").openConnection();
      c.setSSLSocketFactory(tlsFor(s));
      c.setConnectTimeout(timeout);
      c.setReadTimeout(timeout);
      c.setInstanceFollowRedirects(false);
      c.setRequestMethod("HEAD");
      c.connect();
      int code = c.getResponseCode();
      if (code >= 300 && code < 400) throw new IOException("TLS endpoint redirected");
    } catch (IOException e) { throw e; }
    catch (Exception e) { throw new IOException("TLS 연결을 검증하지 못했습니다."); }
    finally { if (c != null) c.disconnect(); }
  }

  private List<String> discover(String vehicle) throws IOException {
    if (!VEHICLE.matcher(vehicle).matches()) throw new IOException("차량 식별자가 올바르지 않습니다.");
    final String nonce = randomHex16();
    final byte[] query = ("PV5-PARK/1 " + vehicle + " " + nonce).getBytes(StandardCharsets.US_ASCII);
    final long deadline = android.os.SystemClock.elapsedRealtime() + DISCOVERY_MS;
    final Set<String> found = Collections.synchronizedSet(new LinkedHashSet<>());
    final List<DatagramSocket> senders = new ArrayList<>();
    final List<InetAddress> destinations = new ArrayList<>();
    DatagramSocket listener = null;
    Thread receiveThread = null;
    try {
      try {
        listener = new DatagramSocket(null);
        listener.setReuseAddress(true);
        listener.bind(new java.net.InetSocketAddress(LOCATOR_PORT));
        listener.setSoTimeout(120);
        final DatagramSocket receiveSocket = listener;
        receiveThread = new Thread(() -> receiveLocators(receiveSocket, vehicle, nonce, deadline, found), "pv5-park-locator");
        receiveThread.setDaemon(true);
        receiveThread.start();
      } catch (IOException ignored) {
        if (listener != null) listener.close();
        listener = null;
      }
      openDiscoverySockets(senders, destinations);
      while (android.os.SystemClock.elapsedRealtime() < deadline) {
        sendDiscovery(query, senders, destinations);
        long sliceEnd = Math.min(deadline, android.os.SystemClock.elapsedRealtime() + 350);
        while (android.os.SystemClock.elapsedRealtime() < sliceEnd) {
          receiveDirect(senders, vehicle, nonce, found);
          try { Thread.sleep(20); }
          catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IOException("차량 검색이 취소되었습니다.");
          }
        }
        if (found.size() >= 16) break;
      }
    } finally {
      for (DatagramSocket socket : senders) socket.close();
      if (listener != null) listener.close();
      if (receiveThread != null) receiveThread.interrupt();
    }
    List<String> result = new ArrayList<>(found);
    if (result.size() > 16) result = result.subList(0, 16);
    return result;
  }

  private void openDiscoverySockets(List<DatagramSocket> sockets, List<InetAddress> destinations) {
    try {
      Enumeration<NetworkInterface> interfaces = NetworkInterface.getNetworkInterfaces();
      while (interfaces != null && interfaces.hasMoreElements()) {
        NetworkInterface ni = interfaces.nextElement();
        try {
          if (!ni.isUp() || ni.isLoopback() || ni.isPointToPoint()) continue;
          for (InterfaceAddress ia : ni.getInterfaceAddresses()) {
            InetAddress local = ia.getAddress();
            InetAddress broadcast = ia.getBroadcast();
            if (!(local instanceof Inet4Address) || broadcast == null || !isPrivateAddress(local.getHostAddress())) continue;
            DatagramSocket socket = new DatagramSocket(null);
            socket.setBroadcast(true);
            socket.bind(new java.net.InetSocketAddress(local, 0));
            sockets.add(socket);
            destinations.add(broadcast);
          }
        } catch (Exception ignored) { }
      }
      DatagramSocket global = new DatagramSocket();
      global.setBroadcast(true);
      sockets.add(global);
      destinations.add(InetAddress.getByName("255.255.255.255"));
    } catch (Exception ignored) { }
  }

  private void sendDiscovery(byte[] query, List<DatagramSocket> sockets, List<InetAddress> destinations) {
    int count = Math.min(sockets.size(), destinations.size());
    for (int i = 0; i < count; i++) {
      try { sockets.get(i).send(new DatagramPacket(query, query.length, destinations.get(i), DISCOVERY_PORT)); }
      catch (Exception ignored) { }
    }
  }

  private void receiveDirect(List<DatagramSocket> sockets, String vehicle, String nonce, Set<String> found) {
    byte[] buf = new byte[256];
    for (DatagramSocket socket : sockets) {
      try {
        socket.setSoTimeout(1);
        DatagramPacket p = new DatagramPacket(buf, buf.length);
        socket.receive(p);
        String host = ipv4(p.getAddress());
        String line = new String(p.getData(), p.getOffset(), p.getLength(), StandardCharsets.US_ASCII);
        if (isPrivateAddress(host) && line.equals("PV5-PARK/1 " + vehicle + " " + nonce + " " + HTTPS_PORT)) found.add(host);
      } catch (SocketTimeoutException ignored) { }
      catch (Exception ignored) { }
    }
  }

  private void receiveLocators(DatagramSocket socket, String vehicle, String nonce, long deadline, Set<String> found) {
    byte[] buf = new byte[256];
    while (!socket.isClosed() && android.os.SystemClock.elapsedRealtime() < deadline && found.size() < 16) {
      try {
        DatagramPacket p = new DatagramPacket(buf, buf.length);
        socket.receive(p);
        String host = ipv4(p.getAddress());
        String line = new String(p.getData(), p.getOffset(), p.getLength(), StandardCharsets.US_ASCII);
        if (isPrivateAddress(host) && line.equals("PV5-PARK/1 HERE " + vehicle + " " + HTTPS_PORT)) found.add(host);
      } catch (SocketTimeoutException ignored) { }
      catch (Exception ignored) { if (socket.isClosed()) return; }
    }
  }

  private Response request(String host, String method, String path, String body, String cookie, int timeout) throws IOException {
    return request(host, method, path, body, cookie, timeout, null, 0);
  }

  private Response request(String host, String method, String path, String body, String cookie, int timeout,
                          SSLSocketFactory explicitSocketFactory, long audioId) throws IOException {
    return request(host, method, path, body, cookie, timeout, explicitSocketFactory, audioId,
        "application/json", audioId == 0 ? 4 * 1024 * 1024 : MAX_AUDIO_BYTES, 0);
  }

  private Response request(String host, String method, String path, String body, String cookie, int timeout,
                           SSLSocketFactory explicitSocketFactory, long audioId, String accept, int limit,
                           long maxDurationMs) throws IOException {
    long started = android.os.SystemClock.elapsedRealtime();
    if (!isPrivateAddress(host)) throw new IOException("차량 주소가 사설 IPv4가 아닙니다.");
    HttpsURLConnection c = null;
    boolean responseDrained = false;
    try {
      c = (HttpsURLConnection) new URL("https://" + host + ":" + HTTPS_PORT + path).openConnection();
      c.setSSLSocketFactory(explicitSocketFactory == null ? tlsFor(requireState()) : explicitSocketFactory);
      if (audioId != 0) {
        synchronized (audioLock) {
          if (audioId != audioSessionId) throw new AudioCancelledException();
          activeAudioConnection = c;
        }
      }
      c.setConnectTimeout(timeout);
      c.setReadTimeout(timeout);
      c.setInstanceFollowRedirects(false);
      c.setRequestMethod(method);
      c.setRequestProperty("Accept", accept);
      if (cookie != null) c.setRequestProperty("Cookie", "__Host-pv5park=" + cookie);
      if (body != null) {
        c.setDoOutput(true);
        c.setRequestProperty("Content-Type", "application/json");
        c.setRequestProperty("Origin", "https://" + host + ":" + HTTPS_PORT);
        byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
        c.setFixedLengthStreamingMode(bytes.length);
        try (OutputStream out = c.getOutputStream()) { out.write(bytes); }
      }
      int code = c.getResponseCode();
      String setCookie = c.getHeaderField("Set-Cookie");
      byte[] data = new byte[0];
      InputStream in = code >= 400 ? c.getErrorStream() : c.getInputStream();
      if (in != null) {
        try (InputStream input = in; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
          byte[] buf = new byte[8192]; int n;
          while ((n = input.read(buf)) != -1) {
            if (maxDurationMs > 0 && android.os.SystemClock.elapsedRealtime() - started > maxDurationMs)
              throw new IOException("차량 응답 시간이 초과되었습니다.");
            if (out.size() + n > limit) throw new IOException("차량 응답이 너무 큽니다.");
            out.write(buf, 0, n);
          }
          data = out.toByteArray();
        }
      }
      if (audioId != 0) {
        synchronized (audioLock) {
          if (audioId != audioSessionId) throw new AudioCancelledException();
        }
      }
      responseDrained = true;
      return new Response(code, setCookie, c.getContentType(), data);
    } catch (IOException e) { throw new IOException("차량과 안전하게 통신하지 못했습니다.", e); }
    finally {
      boolean audioCancelled = false;
      if (audioId != 0) {
        synchronized (audioLock) {
          audioCancelled = audioId != audioSessionId;
          if (activeAudioConnection == c) activeAudioConnection = null;
        }
      }
      if (c != null && (!responseDrained || audioCancelled)) c.disconnect();
    }
  }

  private static String json(String key, String value) throws IOException {
    try { return new JSONObject().put(key, value).toString(); }
    catch (Exception e) { throw new IOException("요청을 만들지 못했습니다."); }
  }

  private static void requireView(String view) {
    if (view == null || !view.matches("[A-Za-z0-9_-]{16,128}")) throw new IllegalArgumentException("잘못된 view token");
  }

  private static void requireCode(Response response, int code, String action) throws IOException {
    if (response.code != code) throw httpError(action, response.code);
  }

  private static IOException httpError(String action, int code) {
    if (code == 401) return new IOException(action + "에 실패했습니다. 차량 등록 상태를 확인하세요. (401)");
    if (code == 403) return new IOException(action + "이 차량 보안 정책에 의해 거부되었습니다. (403)");
    return new IOException(action + "에 실패했습니다. (HTTP " + code + ")");
  }

  private static boolean isAuthFailure(IOException error) {
    String message = error.getMessage();
    return message != null && (message.endsWith("(401)") || message.endsWith("(403)"));
  }

  private static String randomToken() {
    byte[] bytes = new byte[32]; new SecureRandom().nextBytes(bytes);
    return Base64.encodeToString(bytes, Base64.URL_SAFE | Base64.NO_WRAP | Base64.NO_PADDING);
  }

  private static String randomHex16() {
    byte[] bytes = new byte[16]; new SecureRandom().nextBytes(bytes);
    char[] alphabet = "0123456789abcdef".toCharArray(); char[] out = new char[32];
    for (int i = 0; i < bytes.length; i++) { out[2*i] = alphabet[(bytes[i] >> 4) & 15]; out[2*i+1] = alphabet[bytes[i] & 15]; }
    return new String(out);
  }

  private static String ipv4(InetAddress address) {
    return address instanceof Inet4Address ? address.getHostAddress() : "";
  }

  private static boolean isPrivateAddress(String host) {
    String[] part = host.split("\\.", -1);
    if (part.length != 4) return false;
    int[] n = new int[4];
    for (int i=0;i<4;i++) {
      if (part[i].isEmpty() || part[i].length()>3 || (part[i].length()>1 && part[i].charAt(0)=='0')) return false;
      try { n[i] = Integer.parseInt(part[i]); } catch (NumberFormatException e) { return false; }
      if (n[i]<0 || n[i]>255) return false;
    }
    return n[0] == 10 || (n[0] == 172 && n[1] >= 16 && n[1] <= 31) ||
        (n[0] == 192 && n[1] == 168) || (n[0] == 100 && n[1] >= 64 && n[1] <= 127);
  }

  private static final class Response {
    final int code; final String setCookie; final String contentType; final byte[] body;
    Response(int code, String setCookie, String contentType, byte[] body) { this.code = code; this.setCookie = setCookie; this.contentType = contentType; this.body = body; }
  }

  private static boolean isPrivateUnicast(InetAddress address, String host) {
    if (!(address instanceof Inet4Address) || address.isAnyLocalAddress() || address.isLoopbackAddress() ||
        address.isLinkLocalAddress() || address.isMulticastAddress() || address.isSiteLocalAddress() == false) return false;
    String[] p = host.split("\\.", -1);
    if (p.length != 4) return false;
    try {
      int a = Integer.parseInt(p[0]), b = Integer.parseInt(p[1]);
      return a == 10 || (a == 172 && b >= 16 && b <= 31) || (a == 192 && b == 168);
    } catch (NumberFormatException e) { return false; }
  }
}
