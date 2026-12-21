package kr.pv5.parkview;

import android.content.Context;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.os.Build;

import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Arrays;
import java.util.HashSet;

final class AppUpdate {
  static final int MAX_APK_BYTES = 2 * 1024 * 1024;
  final long versionCode;
  final String versionName;
  final int size;
  private final String sha256;

  private AppUpdate(long versionCode, String versionName, int size, String sha256) {
    this.versionCode = versionCode;
    this.versionName = versionName;
    this.size = size;
    this.sha256 = sha256;
  }

  static AppUpdate parse(JSONObject json) throws IOException {
    Object code = json.opt("versionCode"), size = json.opt("size");
    Object name = json.opt("versionName"), hash = json.opt("sha256");
    if (!(code instanceof Integer || code instanceof Long) ||
        !(size instanceof Integer || size instanceof Long) ||
        !(name instanceof String) || !((String) name).matches("[A-Za-z0-9][A-Za-z0-9._+-]{0,39}") ||
        !(hash instanceof String) || !((String) hash).matches("[0-9a-fA-F]{64}"))
      throw new IOException("앱 업데이트 정보 형식이 올바르지 않습니다.");
    long version = ((Number) code).longValue(), bytes = ((Number) size).longValue();
    if (version <= 0 || bytes <= 0 || bytes > MAX_APK_BYTES)
      throw new IOException("앱 업데이트 버전 또는 파일 크기가 올바르지 않습니다.");
    return new AppUpdate(version, (String) name, (int) bytes, (String) hash);
  }

  static long installedVersion(Context context) throws IOException {
    try { return versionCode(context.getPackageManager().getPackageInfo(context.getPackageName(), 0)); }
    catch (PackageManager.NameNotFoundException e) { throw new IOException("설치된 앱 버전을 확인할 수 없습니다."); }
  }

  File verifyAndStage(Context context, byte[] data) throws IOException {
    if (data.length != size) throw new IOException("앱 업데이트 파일 크기가 일치하지 않습니다.");
    try {
      byte[] expected = new byte[32];
      for (int i = 0; i < expected.length; i++)
        expected[i] = (byte) Integer.parseInt(sha256.substring(i * 2, i * 2 + 2), 16);
      if (!MessageDigest.isEqual(expected, MessageDigest.getInstance("SHA-256").digest(data)))
        throw new IOException("앱 업데이트 파일 해시가 일치하지 않습니다.");
    } catch (NoSuchAlgorithmException e) { throw new IOException("앱 업데이트 파일을 검증할 수 없습니다."); }

    File dir = UpdateApkProvider.directory(context);
    if (!dir.isDirectory() && !dir.mkdirs()) throw new IOException("업데이트 임시 저장소를 만들 수 없습니다.");
    File apk = File.createTempFile("parkview-", ".apk", dir);
    boolean verified = false;
    try {
      try (FileOutputStream out = new FileOutputStream(apk)) { out.write(data); }
      verifyPackage(context, apk);
      verified = true;
      return apk;
    } finally {
      if (!verified) apk.delete();
    }
  }

  @SuppressWarnings("deprecation")
  private void verifyPackage(Context context, File apk) throws IOException {
    PackageManager manager = context.getPackageManager();
    int flags = Build.VERSION.SDK_INT >= 28 ? PackageManager.GET_SIGNING_CERTIFICATES : PackageManager.GET_SIGNATURES;
    PackageInfo candidate = manager.getPackageArchiveInfo(apk.getAbsolutePath(), flags);
    PackageInfo installed;
    try { installed = manager.getPackageInfo(context.getPackageName(), flags); }
    catch (PackageManager.NameNotFoundException e) { throw new IOException("설치된 앱의 서명을 확인할 수 없습니다."); }
    if (candidate == null || !installed.packageName.equals(candidate.packageName) ||
        versionCode(candidate) != versionCode || versionCode(candidate) <= versionCode(installed) ||
        !versionName.equals(candidate.versionName))
      throw new IOException("앱 업데이트 패키지 또는 버전이 일치하지 않습니다.");
    Signature[] current = signers(installed), incoming = signers(candidate);
    if (current == null || incoming == null || current.length == 0 || current.length != incoming.length ||
        !new HashSet<>(Arrays.asList(current)).equals(new HashSet<>(Arrays.asList(incoming))))
      throw new IOException("앱 업데이트 서명이 설치된 앱과 일치하지 않습니다.");
  }

  @SuppressWarnings("deprecation")
  private static long versionCode(PackageInfo info) {
    return Build.VERSION.SDK_INT >= 28 ? info.getLongVersionCode() : info.versionCode;
  }

  @SuppressWarnings("deprecation")
  private static Signature[] signers(PackageInfo info) {
    if (Build.VERSION.SDK_INT < 28) return info.signatures;
    return info.signingInfo == null ? null : info.signingInfo.getApkContentsSigners();
  }
}
