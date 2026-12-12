package kr.pv5.parkview;

import android.app.Activity;
import android.app.AlertDialog;
import android.graphics.BitmapFactory;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.View;
import android.view.Window;
import android.view.WindowInsets;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import org.json.JSONArray;
import org.json.JSONObject;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

public final class MainActivity extends Activity {
  private static final int BG = Color.rgb(10, 16, 19), CARD = Color.rgb(20, 29, 33), CARD_ALT = Color.rgb(27, 39, 43);
  private static final int TEXT = Color.rgb(241, 247, 245), MUTED = Color.rgb(162, 180, 176), MINT = Color.rgb(91, 213, 189), RED = Color.rgb(255, 112, 112);
  private final Handler main = new Handler(Looper.getMainLooper());
  private final ExecutorService io = Executors.newSingleThreadExecutor();
  private final AtomicBoolean busy = new AtomicBoolean(false);
  private HotspotClient client;
  private LinearLayout root, videoPanel, statusPanel;
  private TextView connectionLabel, modeTitle, modeDescription, videoMessage, videoStatus, roadTab, driverTab, liveTab, carTab;
  private ImageView frameImage;
  private Button streamButton, registerButton, retryButton, forgetButton;
  private String viewToken, camera = "road";
  private volatile String activeTab = "video";
  private long lifecycle = 0;
  private boolean resumed, streaming, connected, statusParked, registrationKnown;
  private boolean statusRequestInFlight, pendingStart;
  private long pendingStartLifecycle;
  private String pendingStartCamera;
  private boolean registrationDialogShowing;
  private AlertDialog registrationDialog;
  private int frameTick;
  private JSONObject latestStatus;

  private final Runnable statusPoll = new Runnable() {
    @Override public void run() {
      if (!resumed) return;
      final long epoch = lifecycle;
      if (client == null || !registrationKnown) { renderRegistration(); return; }
      if (busy.compareAndSet(false, true)) {
        statusRequestInFlight = true;
        io.execute(() -> {
        JSONObject result = null; Exception failure = null;
        try { result = client.status("status".equals(activeTab)); } catch (Exception e) { failure = e; }
        final JSONObject data = result; final Exception error = failure;
        main.post(() -> {
          busy.set(false);
          statusRequestInFlight = false;
          if (!resumed || epoch != lifecycle) { cancelPendingStart(null); return; }
          if (error != null) { cancelPendingStart("상태 조회에 실패해 영상 시작을 취소했습니다."); onConnectionFailure(error); }
          else {
          showConnectedStatus(data);
            runPendingStartAfterStatus();
          }
        });
        });
      }
      main.postDelayed(this, 2000);
    }
  };

  private final Runnable framePoll = new Runnable() {
    @Override public void run() {
      if (!resumed || !streaming || viewToken == null || !"video".equals(activeTab)) return;
      final long epoch = lifecycle; final String token = viewToken;
      if (busy.compareAndSet(false, true)) io.execute(() -> {
        byte[] jpeg = null; Bitmap bitmap = null; Exception failure = null;
        try { jpeg = client.frame(token); if (jpeg != null && jpeg.length > 0) bitmap = decodeFrame(jpeg); }
        catch (Exception e) { failure = e; }
        final byte[] data = jpeg; final Bitmap decoded = bitmap; final Exception error = failure;
        main.post(() -> {
          busy.set(false);
          if (!resumed || epoch != lifecycle || !streaming || !token.equals(viewToken)) return;
          if (error != null) { stopStream("영상 연결이 끊겼습니다.", true); onConnectionFailure(error); return; }
          if (decoded != null) { frameImage.setImageBitmap(decoded); frameImage.setVisibility(View.VISIBLE); videoMessage.setVisibility(View.GONE); }
          else { frameImage.setImageDrawable(null); frameImage.setVisibility(View.GONE); videoMessage.setText("새 화면을 기다리는 중…"); videoMessage.setVisibility(View.VISIBLE); }
          frameTick++;
          if (frameTick % 3 == 0) videoStatus.setText(data == null ? "화면 준비 중" : "실시간 화면 · 약 3 fps");
          main.postDelayed(this, 333);
        });
      }); else main.postDelayed(this, 100);
    }
  };

  @Override public void onCreate(Bundle state) {
    super.onCreate(state);
    getWindow().setFlags(WindowManager.LayoutParams.FLAG_SECURE, WindowManager.LayoutParams.FLAG_SECURE);
    Window w = getWindow(); w.setStatusBarColor(BG); w.setNavigationBarColor(BG);
    if (android.os.Build.VERSION.SDK_INT >= 29) { w.setNavigationBarContrastEnforced(false); w.setStatusBarContrastEnforced(false); }
    client = new HotspotClient(getApplicationContext());
    buildUi();
  }

  @Override protected void onResume() {
    super.onResume(); resumed = true; lifecycle++;
    main.removeCallbacks(statusPoll); main.removeCallbacks(framePoll);
    checkRegistrationAndConnect();
  }

  @Override protected void onPause() {
    resumed = false; lifecycle++;
    if (registrationDialog != null) { registrationDialog.setOnDismissListener(null); registrationDialog.dismiss(); registrationDialog = null; registrationDialogShowing = false; }
    statusRequestInFlight = false;
    cancelPendingStart(null);
    main.removeCallbacks(statusPoll); main.removeCallbacks(framePoll);
    stopStream("화면을 나가 영상 연결을 종료했습니다.", true);
    super.onPause();
  }

  @Override protected void onDestroy() {
    cancelPendingStart(null);
    main.removeCallbacksAndMessages(null); io.shutdown(); super.onDestroy();
  }

  private void buildUi() {
    root = new LinearLayout(this); root.setOrientation(LinearLayout.VERTICAL); root.setBackgroundColor(BG);
    root.setPadding(dp(18), dp(8), dp(18), dp(12));
    root.setOnApplyWindowInsetsListener((v, insets) -> {
      int top = 0, bottom = 0;
      if (android.os.Build.VERSION.SDK_INT >= 30) {
        android.graphics.Insets bars = insets.getInsets(WindowInsets.Type.systemBars()); top = bars.top; bottom = bars.bottom;
      } else { top = insets.getSystemWindowInsetTop(); bottom = insets.getSystemWindowInsetBottom(); }
      v.setPadding(dp(18), top + dp(8), dp(18), bottom + dp(8)); return insets;
    });

    LinearLayout header = row(); header.setGravity(Gravity.CENTER_VERTICAL);
    TextView title = label("PV5", 25, TEXT, true); header.addView(title, new LinearLayout.LayoutParams(0, -2, 1));
    connectionLabel = label("연결 확인 중", 13, MUTED, true); header.addView(connectionLabel);
    root.addView(header, params(-1, dp(46)));

    LinearLayout modeCard = column(); modeCard.setPadding(dp(17), dp(14), dp(17), dp(14)); modeCard.setBackground(round(CARD, 18));
    LinearLayout modeLine = row(); modeLine.setGravity(Gravity.CENTER_VERTICAL);
    TextView led = label("●", 16, MINT, true); modeLine.addView(led);
    modeTitle = label("차량 상태 대기", 20, TEXT, true); LinearLayout.LayoutParams mt = new LinearLayout.LayoutParams(0, -2, 1); mt.leftMargin = dp(10); modeLine.addView(modeTitle, mt);
    modeCard.addView(modeLine);
    modeDescription = label("등록된 휴대폰으로 차량 상태를 확인합니다.", 13, MUTED, false); modeDescription.setPadding(0, dp(6), 0, 0); modeCard.addView(modeDescription);
    LinearLayout.LayoutParams mcp = params(-1, -2); mcp.topMargin = dp(6); root.addView(modeCard, mcp);

    LinearLayout tabs = row(); tabs.setPadding(dp(4), dp(4), dp(4), dp(4)); tabs.setBackground(round(CARD_ALT, 16));
    liveTab = tabLabel("영상", "video"); carTab = tabLabel("차량 상태", "status"); tabs.addView(liveTab, new LinearLayout.LayoutParams(0, dp(48), 1)); tabs.addView(carTab, new LinearLayout.LayoutParams(0, dp(48), 1));
    LinearLayout.LayoutParams tp = params(-1, -2); tp.topMargin = dp(12); root.addView(tabs, tp);

    ScrollView scroll = new ScrollView(this); scroll.setFillViewport(false); scroll.setClipToPadding(false); scroll.setVerticalScrollBarEnabled(false);
    LinearLayout content = column(); content.setPadding(0, dp(12), 0, dp(10));
    videoPanel = column(); buildVideoPanel(); content.addView(videoPanel, params(-1, -2));
    statusPanel = column(); statusPanel.setVisibility(View.GONE); content.addView(statusPanel, params(-1, -2));
    scroll.addView(content); root.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1));

    LinearLayout footer = row(); footer.setGravity(Gravity.CENTER_VERTICAL);
    retryButton = smallButton("다시 연결", false); retryButton.setOnClickListener(v -> connect(true)); footer.addView(retryButton, new LinearLayout.LayoutParams(0, dp(48), 1));
    forgetButton = smallButton("등록 해제", false); LinearLayout.LayoutParams fp = new LinearLayout.LayoutParams(0, dp(48), 1); fp.leftMargin = dp(8); footer.addView(forgetButton, fp);
    forgetButton.setOnClickListener(v -> confirmForget());
    registerButton = smallButton("휴대폰 등록", true); registerButton.setOnClickListener(v -> findRegistration());
    LinearLayout.LayoutParams rp = params(-1, dp(50)); rp.topMargin = dp(8); root.addView(footer, params(-1, dp(48))); root.addView(registerButton, rp);
    setContentView(root);
    chooseTab("video");
  }

  private void buildVideoPanel() {
    LinearLayout cameraRow = row(); cameraRow.setGravity(Gravity.CENTER_VERTICAL);
    TextView cameraTitle = label("카메라", 14, MUTED, true); cameraRow.addView(cameraTitle, new LinearLayout.LayoutParams(0, dp(44), 1));
    roadTab = cameraLabel("전방", "road"); driverTab = cameraLabel("실내", "driver"); cameraRow.addView(roadTab, params(dp(78), dp(40)));
    LinearLayout.LayoutParams dpv = params(dp(78), dp(48)); dpv.leftMargin = dp(7); cameraRow.addView(driverTab, dpv); videoPanel.addView(cameraRow);

    FrameLayout preview = new FrameLayout(this); preview.setBackground(round(Color.rgb(5, 9, 11), 18));
    frameImage = new ImageView(this); frameImage.setScaleType(ImageView.ScaleType.FIT_CENTER); preview.addView(frameImage, new FrameLayout.LayoutParams(-1, -1));
    videoMessage = label("주차 상태에서만 영상을 볼 수 있습니다.\n영상 시작을 누르면 연결합니다.", 15, MUTED, true); videoMessage.setGravity(Gravity.CENTER); videoMessage.setTextAlignment(View.TEXT_ALIGNMENT_CENTER); videoMessage.setPadding(dp(22), dp(14), dp(22), dp(14)); preview.addView(videoMessage, new FrameLayout.LayoutParams(-1, -1));
    LinearLayout.LayoutParams pp = params(-1, dp(224)); pp.topMargin = dp(5); videoPanel.addView(preview, pp);
    videoStatus = label("영상 대기", 13, MUTED, false); videoStatus.setPadding(dp(2), dp(8), 0, dp(2)); videoPanel.addView(videoStatus);
    streamButton = smallButton("영상 시작", true);
    LinearLayout.LayoutParams sp = params(-1, dp(52));
    sp.topMargin = dp(8);
    videoPanel.addView(streamButton, videoPanel.indexOfChild(preview), sp);
    streamButton.setOnClickListener(v -> { if (streaming) stopStream("영상 연결을 종료했습니다.", true); else startStream(); });
  }

  private void connect(boolean showFeedback) {
    if (!resumed || client == null || !registrationKnown) { renderRegistration(); return; }
    if (!busy.compareAndSet(false, true)) {
      main.postDelayed(() -> { if (resumed) connect(showFeedback); }, 250);
      return;
    }
    if (registerButton != null) registerButton.setVisibility(View.GONE);
    if (retryButton != null) retryButton.setEnabled(true);
    if (forgetButton != null) forgetButton.setEnabled(true);
    setConnection("차량 찾는 중", false);
    final long epoch = lifecycle;
    io.execute(() -> {
      Exception failure = null; JSONObject data = null;
      try { client.connect(); data = client.status("status".equals(activeTab)); } catch (Exception e) { failure = e; }
      final Exception error = failure; final JSONObject result = data;
      main.post(() -> {
        busy.set(false);
        if (!resumed || epoch != lifecycle) return;
        if (error != null) { onConnectionFailure(error); return; }
        showConnectedStatus(result);
        if (showFeedback) videoStatus.setText("연결을 다시 확인했습니다.");
        main.removeCallbacks(statusPoll); main.post(statusPoll);
      });
    });
  }

  private void startStream() {
    if (!resumed || !connected) {
      videoStatus.setText("차량 연결 후 사용할 수 있습니다."); return;
    }
    if (busy.get()) {
      if (statusRequestInFlight) {
        if (!pendingStart) {
          pendingStart = true; pendingStartCamera = camera; pendingStartLifecycle = lifecycle;
          videoStatus.setText("최신 차량 상태 확인 후 영상을 시작합니다.");
        }
        return;
      }
      videoStatus.setText("다른 연결 작업이 끝난 뒤 다시 눌러 주세요."); return;
    }
    if (!statusParked) { videoStatus.setText("주차 상태에서만 영상을 시작할 수 있습니다."); return; }
    beginStream(camera, lifecycle);
  }

  private void beginStream(String selectedCamera, long epoch) {
    if (!busy.compareAndSet(false, true)) return;
    videoStatus.setText("카메라 연결 중…"); videoMessage.setText("첫 화면을 기다리고 있습니다.");
    io.execute(() -> {
      String token = null; Exception error = null;
      try { token = client.start(selectedCamera); } catch (Exception e) { error = e; }
      final String result = token; final Exception failure = error;
      main.post(() -> {
        busy.set(false);
        if (!resumed || epoch != lifecycle || !"video".equals(activeTab) || !selectedCamera.equals(camera)) { if (result != null) queueStop(result); return; }
        if (failure != null || result == null || result.isEmpty()) { videoStatus.setText("영상 연결에 실패했습니다. 연결을 다시 확인해 주세요."); return; }
        viewToken = result; streaming = true; frameTick = 0; streamButton.setText("영상 종료"); videoStatus.setText("화면 준비 중"); main.removeCallbacks(framePoll); main.post(framePoll);
      });
    });
  }

  private void stopStream(String message, boolean notifyServer) {
    main.removeCallbacks(framePoll);
    String old = viewToken; viewToken = null; streaming = false;
    if (streamButton != null) streamButton.setText("영상 시작");
    if (videoStatus != null) videoStatus.setText(message);
    if (frameImage != null) { frameImage.setImageDrawable(null); frameImage.setVisibility(View.GONE); }
    if (videoMessage != null) { videoMessage.setText(message); videoMessage.setVisibility(View.VISIBLE); }
    if (notifyServer && old != null) queueStop(old);
  }

  private void queueStop(String token) {
    if (client != null) io.execute(() -> { try { client.stop(token); } catch (Exception ignored) {} });
  }

  private void chooseTab(String tab) {
    if (tab.equals(activeTab) && videoPanel != null && ("video".equals(tab) ? videoPanel.getVisibility() == View.VISIBLE : statusPanel.getVisibility() == View.VISIBLE)) return;
    activeTab = tab;
    if (!"video".equals(tab)) cancelPendingStart("화면이 바뀌어 영상 시작을 취소했습니다.");
    if (videoPanel != null) { videoPanel.setVisibility("video".equals(tab) ? View.VISIBLE : View.GONE); statusPanel.setVisibility("status".equals(tab) ? View.VISIBLE : View.GONE); }
    styleTab(liveTab, "video".equals(tab)); styleTab(carTab, "status".equals(tab));
    if (!"video".equals(tab)) stopStream("차량 상태 화면으로 이동해 영상을 종료했습니다.", true);
    if (statusPanel != null) renderGroups(latestStatus);
    if (resumed) { main.removeCallbacks(statusPoll); main.post(statusPoll); }
  }

  private void renderStatus(JSONObject data) {
    if (data == null) return;
    statusParked = data.optBoolean("parked", false);
    if (!statusParked) cancelPendingStart("주차 상태가 아니어서 영상 시작을 취소했습니다.");
    String mode = data.optString("mode", "unavailable");
    String headline, detail;
    switch (mode) {
      case "parked": headline = "주차 상태"; detail = "주차 중입니다. 영상 기능을 사용할 수 있습니다."; break;
      case "low_power": headline = "저전력 대기"; detail = "영상 시작을 누르면 주차 카메라가 켜집니다."; break;
      case "onroad": headline = "주행 상태"; detail = "차량 상태를 확인할 수 있습니다. 영상은 P단에서 사용할 수 있습니다."; break;
      default: headline = "주차 확인 대기"; detail = "최근 차량 신호를 기다리고 있습니다.";
    }
    modeTitle.setText(headline); modeDescription.setText(detail); modeTitle.setTextColor("unavailable".equals(mode) ? RED : TEXT);
    if (!statusParked && streaming) stopStream("주차 상태가 아니어서 영상을 종료했습니다.", true);
    renderGroups(data);
  }

  private void renderGroups(JSONObject data) {
    if (statusPanel == null) return;
    statusPanel.removeAllViews();
    if (data == null) { statusPanel.addView(infoCard("차량 상태", "연결 중입니다.")); return; }
    JSONArray groups = data.optJSONArray("groups");
    if (groups == null || groups.length() == 0) { statusPanel.addView(infoCard("차량 상태", "표시할 최신 정보가 없습니다.")); return; }
    for (int i = 0; i < groups.length(); i++) {
      JSONObject group = groups.optJSONObject(i); if (group == null) continue;
      LinearLayout card = column(); card.setPadding(dp(15), dp(13), dp(15), dp(9)); card.setBackground(round(CARD, 16));
      TextView heading = label(group.optString("title", "차량 정보"), 16, TEXT, true); card.addView(heading);
      JSONArray items = group.optJSONArray("items");
      if (items != null) for (int j = 0; j < items.length(); j++) {
        JSONObject item = items.optJSONObject(j); if (item == null) continue;
        LinearLayout line = row(); line.setGravity(Gravity.CENTER_VERTICAL); line.setPadding(0, dp(11), 0, dp(11));
        TextView name = label(item.optString("label", "항목"), 13, MUTED, false); line.addView(name, new LinearLayout.LayoutParams(0, -2, 1));
        Object value = item.opt("value"); TextView val = label(value == null || value == JSONObject.NULL ? "—" : String.valueOf(value), 14, TEXT, true); val.setGravity(Gravity.RIGHT); val.setMaxWidth(dp(150)); line.addView(val);
        card.addView(line);
        View divider = new View(this); divider.setBackgroundColor(Color.rgb(43, 57, 61)); card.addView(divider, params(-1, dp(1)));
      }
      LinearLayout.LayoutParams cp = params(-1, -2); cp.topMargin = dp(i == 0 ? 0 : 10); statusPanel.addView(card, cp);
    }
  }

  private Bitmap decodeFrame(byte[] jpeg) {
    BitmapFactory.Options bounds = new BitmapFactory.Options(); bounds.inJustDecodeBounds = true;
    BitmapFactory.decodeByteArray(jpeg, 0, jpeg.length, bounds);
    int target = Math.max(640, Math.min(1280, getResources().getDisplayMetrics().widthPixels));
    int sample = 1;
    while (bounds.outWidth / sample > target) sample *= 2;
    BitmapFactory.Options options = new BitmapFactory.Options(); options.inSampleSize = sample;
    return BitmapFactory.decodeByteArray(jpeg, 0, jpeg.length, options);
  }

  private void renderRegistration() {
    connected = false; statusParked = false; latestStatus = null; stopStream("휴대폰을 등록한 뒤 차량에 연결하세요.", true);
    setConnection("휴대폰 등록 필요", false); modeTitle.setText("안전한 연결 준비"); modeDescription.setText("휴대폰을 차량 핫스팟에 연결한 뒤 등록을 시작하세요.");
    videoMessage.setText("차량 핫스팟에 연결한 뒤 휴대폰을 등록해 주세요."); videoStatus.setText("차량을 찾을 준비가 되었습니다.");
    if (registerButton != null) { registerButton.setText("휴대폰 등록"); registerButton.setVisibility(View.VISIBLE); }
    if (retryButton != null) retryButton.setEnabled(false);
    if (forgetButton != null) forgetButton.setEnabled(false);
  }

  private void findRegistration() {
    if (!resumed || client == null || registrationDialogShowing || !busy.compareAndSet(false, true)) return;
    final long epoch = lifecycle;
    registerButton.setEnabled(false);
    videoStatus.setText("차량 핫스팟에서 등록 정보를 찾는 중…");
    io.execute(() -> {
      String fingerprint = null; Exception failure = null;
      try { fingerprint = client.findRegistration(); } catch (Exception e) { failure = e; }
      final String found = fingerprint; final Exception error = failure;
      main.post(() -> {
        busy.set(false);
        if (registerButton != null) registerButton.setEnabled(true);
        if (!resumed || epoch != lifecycle || isFinishing()) return;
        if (error != null || found == null) {
          videoStatus.setText(error == null ? "차량 등록 정보를 찾지 못했습니다." : usefulRegistrationError(error));
          return;
        }
        showRegistrationConfirmation(found, epoch);
      });
    });
  }

  private void showRegistrationConfirmation(String fingerprint, long epoch) {
    if (!resumed || epoch != lifecycle || isFinishing() || registrationDialogShowing) return;
    registrationDialogShowing = true;
    AlertDialog dialog = new AlertDialog.Builder(this).setTitle("차량 등록 확인")
        .setMessage("차량 화면에 표시된 지문과 아래 값이 같은지 확인하세요.\n\n" + fingerprint + "\n\n같을 때만 등록을 진행합니다.")
        .setNegativeButton("취소", (d, w) -> { registrationDialogShowing = false; if (resumed && epoch == lifecycle) videoStatus.setText("등록을 취소했습니다. 차량을 다시 찾을 수 있습니다."); })
        .setPositiveButton("같음 · 등록", null).create();
    registrationDialog = dialog;
    dialog.setOnCancelListener(d -> { registrationDialogShowing = false; });
    dialog.setOnDismissListener(d -> { registrationDialogShowing = false; });
    dialog.setOnShowListener(d -> dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
      if (!resumed || epoch != lifecycle || !busy.compareAndSet(false, true)) return;
      dialog.getButton(AlertDialog.BUTTON_POSITIVE).setEnabled(false);
      dialog.getButton(AlertDialog.BUTTON_NEGATIVE).setEnabled(false);
      videoStatus.setText("차량 등록을 확인하는 중…");
      io.execute(() -> {
        Exception failure = null;
        try { client.confirmRegistration(fingerprint); } catch (Exception e) { failure = e; }
        final Exception error = failure;
        main.post(() -> {
          busy.set(false);
          if (registerButton != null) registerButton.setEnabled(true);
          if (!resumed || epoch != lifecycle || isFinishing()) { dialog.dismiss(); registrationDialog = null; return; }
          if (error != null) {
            dialog.dismiss(); registrationDialog = null; registerButton.setEnabled(true);
            videoStatus.setText(usefulRegistrationError(error));
            return;
          }
          dialog.dismiss(); registrationDialog = null; registrationKnown = true;
          videoStatus.setText("휴대폰 등록 완료 · 차량 상태를 확인합니다."); loadStatusWithCurrentSession();
        });
      });
    }));
    dialog.show();
  }

  private String usefulRegistrationError(Exception e) {
    String message = e.getMessage();
    if (message == null || message.trim().isEmpty()) return "차량 등록에 실패했습니다. 핫스팟 연결을 확인하고 다시 시도해 주세요.";
    return message;
  }

  private void loadStatusWithCurrentSession() {
    if (!resumed || client == null) return;
    if (!busy.compareAndSet(false, true)) { main.postDelayed(this::loadStatusWithCurrentSession, 250); return; }
    if (registerButton != null) registerButton.setVisibility(View.GONE);
    if (retryButton != null) retryButton.setEnabled(true);
    if (forgetButton != null) forgetButton.setEnabled(true);
    setConnection("차량 상태 확인 중", false);
    final long epoch = lifecycle;
    io.execute(() -> {
      JSONObject result = null; Exception failure = null;
      try { result = client.status("status".equals(activeTab)); } catch (Exception e) { failure = e; }
      final JSONObject data = result; final Exception error = failure;
      main.post(() -> {
        busy.set(false);
        if (!resumed || epoch != lifecycle) return;
        if (error != null) { onConnectionFailure(error); return; }
        showConnectedStatus(data);
        videoStatus.setText("차량 등록 및 연결이 완료되었습니다.");
        main.removeCallbacks(statusPoll); main.post(statusPoll);
      });
    });
  }

  private void showConnectedStatus(JSONObject data) {
    connected = true; latestStatus = data; renderStatus(data); setConnection("차량에 연결됨", true);
  }

  private void confirmForget() {
    new AlertDialog.Builder(this).setTitle("휴대폰 등록 해제")
        .setMessage("이 기기에 저장된 차량 등록 정보를 지울까요? 다시 연결하려면 차량에서 새 등록을 진행해야 합니다.")
        .setNegativeButton("취소", (d, w) -> {}).setPositiveButton("등록 해제", (d, w) -> forgetNow()).show();
  }

  private void forgetNow() {
    stopStream("등록 정보를 지웠습니다.", true); connected = false;
    if (!busy.compareAndSet(false, true)) { videoStatus.setText("연결 작업이 끝난 뒤 다시 시도해 주세요."); return; }
    final long epoch = lifecycle;
    io.execute(() -> {
      Exception failure = null; try { client.forget(); } catch (Exception e) { failure = e; }
      final Exception error = failure;
      main.post(() -> { busy.set(false); if (!resumed || epoch != lifecycle) return; if (error != null) videoStatus.setText("등록 정보를 지우지 못했습니다."); else { registrationKnown = false; renderRegistration(); } });
    });
  }

  private void onConnectionFailure(Exception e) {
    cancelPendingStart("연결이 끊겨 영상 시작을 취소했습니다.");
    stopStream("연결이 끊겨 영상을 종료했습니다.", true);
    connected = false; statusParked = false; latestStatus = null;
    modeTitle.setText("차량 연결 대기"); modeDescription.setText("차량이 휴대폰 핫스팟에 연결되어 있는지 확인합니다.");
    setConnection("연결 끊김", false); videoStatus.setText("자동 연결을 다시 시도합니다. 차량이 휴대폰 핫스팟에 연결되어 있는지 확인해 주세요.");
    if (registerButton != null) registerButton.setVisibility(View.GONE);
    if (retryButton != null) retryButton.setEnabled(true);
    if (forgetButton != null) forgetButton.setEnabled(true);
    if (frameImage != null) { frameImage.setImageDrawable(null); frameImage.setVisibility(View.GONE); }
    if (videoMessage != null) { videoMessage.setText("콤마가 이 휴대폰의 핫스팟에 연결되면 다시 찾습니다."); videoMessage.setVisibility(View.VISIBLE); }
    renderGroups(null);
    if (resumed) { main.removeCallbacks(statusPoll); main.postDelayed(() -> connect(false), 4000); }
  }

  private void checkRegistrationAndConnect() {
    final long epoch = lifecycle;
    io.execute(() -> {
      boolean registered = false;
      try { registered = client.isRegistered(); } catch (Exception ignored) {}
      final boolean hasRegistration = registered;
      main.post(() -> {
        if (!resumed || epoch != lifecycle) return;
        registrationKnown = hasRegistration;
        if (hasRegistration) connect(false); else renderRegistration();
      });
    });
  }

  private void runPendingStartAfterStatus() {
    if (!pendingStart) return;
    String requestedCamera = pendingStartCamera;
    long requestedLifecycle = pendingStartLifecycle;
    pendingStart = false; pendingStartCamera = null;
    if (!resumed || requestedLifecycle != lifecycle || !"video".equals(activeTab) || !requestedCamera.equals(camera)) return;
    if (!connected || !statusParked) {
      videoStatus.setText("최신 차량 상태가 주차가 아니어서 영상 시작을 취소했습니다."); return;
    }
    beginStream(requestedCamera, requestedLifecycle);
  }

  private void cancelPendingStart(String message) {
    if (!pendingStart) return;
    pendingStart = false; pendingStartCamera = null;
    if (message != null && videoStatus != null) videoStatus.setText(message);
  }

  private TextView tabLabel(String text, String tab) {
    TextView t = label(text, 14, TEXT, true); t.setGravity(Gravity.CENTER); t.setOnClickListener(v -> chooseTab(tab)); return t;
  }
  private TextView cameraLabel(String text, String value) {
    TextView t = label(text, 13, TEXT, true); t.setGravity(Gravity.CENTER); t.setBackground(round(value.equals(camera) ? MINT : CARD_ALT, 12));
    t.setOnClickListener(v -> {
      if (!value.equals(camera)) cancelPendingStart("카메라가 바뀌어 영상 시작을 취소했습니다.");
      if (streaming) stopStream("카메라를 바꿨습니다. 영상을 다시 시작하세요.", true);
      camera = value; styleCameraTabs();
    }); return t;
  }
  private void styleCameraTabs() { if (roadTab != null) roadTab.setBackground(round("road".equals(camera) ? MINT : CARD_ALT, 12)); if (driverTab != null) driverTab.setBackground(round("driver".equals(camera) ? MINT : CARD_ALT, 12)); }
  private void styleTab(TextView view, boolean selected) { if (view != null) { view.setBackground(round(selected ? CARD : Color.TRANSPARENT, 13)); view.setTextColor(selected ? MINT : MUTED); } }
  private void setConnection(String text, boolean online) { if (connectionLabel != null) { connectionLabel.setText((online ? "●  " : "○  ") + text); connectionLabel.setTextColor(online ? MINT : MUTED); } }
  private TextView label(String text, int size, int color, boolean bold) { TextView v = new TextView(this); v.setText(text); v.setTextSize(size); v.setTextColor(color); if (bold) v.setTypeface(Typeface.DEFAULT, Typeface.BOLD); v.setIncludeFontPadding(true); return v; }
  private Button smallButton(String text, boolean primary) { Button b = new Button(this); b.setText(text); b.setAllCaps(false); b.setTextSize(14); b.setMinHeight(dp(48)); b.setTextColor(primary ? Color.rgb(5, 31, 27) : TEXT); b.setBackground(round(primary ? MINT : CARD_ALT, 15)); b.setPadding(dp(14), 0, dp(14), 0); return b; }
  private LinearLayout row() { LinearLayout l = new LinearLayout(this); l.setOrientation(LinearLayout.HORIZONTAL); return l; }
  private LinearLayout column() { LinearLayout l = new LinearLayout(this); l.setOrientation(LinearLayout.VERTICAL); return l; }
  private TextView infoCard(String title, String body) { TextView t = label(title + "\n" + body, 14, MUTED, false); t.setPadding(dp(15), dp(14), dp(15), dp(14)); t.setBackground(round(CARD, 16)); return t; }
  private GradientDrawable round(int color, int radius) { GradientDrawable d = new GradientDrawable(); d.setColor(color); d.setCornerRadius(dp(radius)); return d; }
  private LinearLayout.LayoutParams params(int width, int height) { return new LinearLayout.LayoutParams(width, height); }
  private int dp(int px) { return Math.round(px * getResources().getDisplayMetrics().density); }
}
