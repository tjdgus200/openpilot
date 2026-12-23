package kr.pv5.parkview;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ComponentName;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.net.Uri;
import android.provider.Settings;
import android.graphics.BitmapFactory;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioTrack;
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
import java.io.File;
import java.io.IOException;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

public final class MainActivity extends Activity {
  private static final int BG = Color.rgb(10, 16, 19), CARD = Color.rgb(20, 29, 33), CARD_ALT = Color.rgb(27, 39, 43);
  private static final int TEXT = Color.rgb(241, 247, 245), MUTED = Color.rgb(162, 180, 176), MINT = Color.rgb(91, 213, 189), RED = Color.rgb(255, 112, 112);
  private static final int UPDATE_PERMISSION = 40, UPDATE_READY = 41, UPDATE_INSTALLER = 42;
  private Button updateButton;
  private TextView updateStatus;
  private LinearLayout statusRows, settingsPanel;
  private VehicleCard vehicleCard;
  private TripPanel mapPanel, historyPanel;
  private TextView mapTab, historyTab, settingsTab, registrationNotice, receivedAt, modeLed;
  private JSONObject tripData;
  private boolean tripsLoading, tripsRequested;
  private long tripGeneration, lastStatusTime;
  private String tripNotice;
  private File stagedUpdate;
  private long updateBaseVersion;
  private int updateStep;
  private boolean updateChecking;
  private final Handler main = new Handler(Looper.getMainLooper());
  private final ExecutorService io = Executors.newSingleThreadExecutor();
  private final ExecutorService audioIo = Executors.newSingleThreadExecutor();
  private final AtomicBoolean busy = new AtomicBoolean(false);
  private HotspotClient client;
  private FrameLayout host, fullscreenOverlay;
  private LinearLayout root, videoPanel, statusPanel, header, tabs, footer, content, fullscreenControls;
  private android.widget.ScrollView scroll;
  private TextView connectionLabel, modeTitle, modeDescription, videoMessage, videoStatus, roadTab, wideTab, driverTab, carTab;
  private ImageView frameImage;
  private Button streamButton, registerButton, retryButton, forgetButton, fullscreenButton, audioButton;
  private Button fullRoadButton, fullWideButton, fullDriverButton, fullExitButton, fullAudioButton;
  private TextView audioIndicator;
  private FrameLayout preview;
  private String viewToken, camera = "road";
  private volatile String activeTab = "";
  private long lifecycle = 0;
  private boolean resumed, streaming, streamWanted, streamOpenInFlight, connected, statusParked, registrationKnown;
  private boolean statusRequestInFlight, statusDue, frameRequestInFlight, pendingStart;
  private long pendingStartLifecycle;
  private String pendingStartCamera;
  private boolean registrationDialogShowing;
  private AlertDialog registrationDialog;
  private JSONObject latestStatus;
  private boolean fullscreen;
  private boolean showingLastStatusReceipt;
  private boolean audioActive, audioMuted, audioUnsupported;
  private volatile long audioGeneration;
  private long audioSessionId;
  private volatile AudioTrack activeAudioTrack;
  private long lastFrameAtMs;
  private long streamRequestGeneration;
  private String pendingCameraSwitch;

  private final Runnable statusPoll = new Runnable() {
    @Override public void run() {
      if (!resumed) return;
      final long epoch = lifecycle;
      if (client == null || !registrationKnown) { renderRegistration(); return; }
      if (busy.compareAndSet(false, true)) {
        statusDue = false;
        statusRequestInFlight = true;
        final boolean includeDetails = "status".equals(activeTab);
        io.execute(() -> {
        JSONObject result = null; Exception failure = null;
        try { result = client.status(includeDetails); } catch (Exception e) { failure = e; }
        final JSONObject data = result; final Exception error = failure;
        main.post(() -> {
          busy.set(false);
          statusRequestInFlight = false;
          if (!resumed || epoch != lifecycle) { cancelPendingStart(null); return; }
          if (error != null) { cancelPendingStart("상태 조회에 실패해 영상 시작을 취소했습니다."); onConnectionFailure(error); }
          else {
          showConnectedStatus(data, includeDetails);
            runPendingStartAfterStatus();
            if (streaming) { main.removeCallbacks(framePoll); main.post(framePoll); }
            main.postDelayed(statusPoll, 2000);
          }
        });
        });
      } else {
        if (frameRequestInFlight) {
          // A due status takes the next completed frame slot exactly once.
          statusDue = true;
        } else {
          main.postDelayed(this, 250);
        }
      }
    }
  };

  private final Runnable framePoll = new Runnable() {
    @Override public void run() {
      if (!resumed || !streaming || viewToken == null || !"video".equals(activeTab)) return;
      final long epoch = lifecycle; final String token = viewToken;
      if (busy.compareAndSet(false, true)) {
        frameRequestInFlight = true;
        io.execute(() -> {
        byte[] jpeg = null; Bitmap bitmap = null; Exception failure = null;
        try { jpeg = client.frame(token); if (jpeg != null && jpeg.length > 0) bitmap = decodeFrame(jpeg); }
        catch (Exception e) { failure = e; }
        final Bitmap decoded = bitmap; final Exception error = failure;
        main.post(() -> {
          busy.set(false);
          frameRequestInFlight = false;
          if (!resumed || epoch != lifecycle || !streaming || !token.equals(viewToken)) return;
          if (error != null) { statusDue = false; stopStream("영상 연결이 끊겼습니다.", true); onConnectionFailure(error); return; }
          if (decoded != null) {
            frameImage.setImageBitmap(decoded); frameImage.setVisibility(View.VISIBLE); videoMessage.setVisibility(View.GONE);
            lastFrameAtMs = android.os.SystemClock.elapsedRealtime();
            videoStatus.setText("실시간 화면");
          } else {
            // Keep the last fresh image visible through ordinary capture gaps.
            if (frameImage.getVisibility() != View.VISIBLE) {
              videoMessage.setText("새 화면을 기다리는 중…"); videoMessage.setVisibility(View.VISIBLE);
              videoStatus.setText("화면 준비 중");
            } else if (android.os.SystemClock.elapsedRealtime() - lastFrameAtMs > 1200) {
              frameImage.setImageDrawable(null); frameImage.setVisibility(View.GONE);
              videoMessage.setText("새 화면을 기다리는 중…"); videoMessage.setVisibility(View.VISIBLE);
              videoStatus.setText("화면 준비 중"); lastFrameAtMs = 0;
            }
          }
          if (statusDue) {
            statusDue = false;
            main.removeCallbacks(framePoll);
            main.post(statusPoll);
          } else if (decoded != null) {
            main.post(this);
          } else {
            long sinceFrame = android.os.SystemClock.elapsedRealtime() - lastFrameAtMs;
            main.postDelayed(this, lastFrameAtMs != 0 && sinceFrame < 250 ? 10 : 50);
          }
        });
        });
      } else main.postDelayed(this, 50);
    }
  };

  @Override public void onCreate(Bundle state) {
    super.onCreate(state);
    getWindow().setFlags(WindowManager.LayoutParams.FLAG_SECURE, WindowManager.LayoutParams.FLAG_SECURE);
    Window w = getWindow(); w.setStatusBarColor(BG); w.setNavigationBarColor(BG);
    if (android.os.Build.VERSION.SDK_INT >= 29) { w.setNavigationBarContrastEnforced(false); w.setStatusBarContrastEnforced(false); }
    client = new HotspotClient(getApplicationContext());
    buildUi();
    if (state != null) {
      int step = state.getInt("updateStep");
      File saved = UpdateApkProvider.file(this, state.getString("updateFile"));
      if (saved != null && saved.isFile() &&
          (step == UPDATE_PERMISSION || step == UPDATE_READY || step == UPDATE_INSTALLER)) {
        stagedUpdate = saved;
        updateStep = step;
        updateBaseVersion = state.getLong("updateBaseVersion");
        chooseTab("settings");
      }
    }
  }

  @Override protected void onSaveInstanceState(Bundle state) {
    super.onSaveInstanceState(state);
    if (stagedUpdate != null) {
      state.putString("updateFile", stagedUpdate.getName());
      state.putLong("updateBaseVersion", updateBaseVersion);
      state.putInt("updateStep", updateStep);
    }
  }

  @Override protected void onResume() {
    super.onResume(); resumed = true; lifecycle++;
    main.removeCallbacks(statusPoll); main.removeCallbacks(framePoll);
    updateControls();
    checkRegistrationAndConnect();
  }

  @Override protected void onPause() {
    resumed = false; lifecycle++;
    clearTrips();
    connected = false;
    statusParked = false;
    showingLastStatusReceipt = latestStatus != null;
    if (showingLastStatusReceipt) renderGroups(latestStatus);
    setConnection("연결 확인 중", false);
    modeTitle.setText("주차 상태 확인 대기");
    modeDescription.setText("차량 연결을 다시 확인합니다.");
    if (stagedUpdate == null && updateChecking) updateStatus.setText("업데이트 확인을 중단했습니다.");
    if (registrationDialog != null) { registrationDialog.setOnDismissListener(null); registrationDialog.dismiss(); registrationDialog = null; registrationDialogShowing = false; }
    statusRequestInFlight = false;
    statusDue = false;
    cancelPendingStart(null);
    main.removeCallbacks(statusPoll); main.removeCallbacks(framePoll);
    stopStream("화면을 나가 영상 연결을 종료했습니다.", true);
    super.onPause();
  }

  @Override protected void onDestroy() {
    cancelPendingStart(null);
    stopAudio("차내 오디오 종료", true);
    main.removeCallbacksAndMessages(null); io.shutdown(); audioIo.shutdownNow(); super.onDestroy();
  }

  private void buildUi() {
    host = new FrameLayout(this); host.setBackgroundColor(BG);
    root = new LinearLayout(this); root.setOrientation(LinearLayout.VERTICAL); root.setBackgroundColor(BG);
    root.setPadding(dp(18), dp(8), dp(18), dp(12));
    root.setOnApplyWindowInsetsListener((v, insets) -> {
      int top = 0, bottom = 0;
      if (android.os.Build.VERSION.SDK_INT >= 30) {
        android.graphics.Insets bars = insets.getInsets(WindowInsets.Type.systemBars()); top = bars.top; bottom = bars.bottom;
      } else { top = insets.getSystemWindowInsetTop(); bottom = insets.getSystemWindowInsetBottom(); }
      v.setPadding(dp(18), top + dp(8), dp(18), bottom + dp(8)); return insets;
    });

    header = row(); header.setGravity(Gravity.CENTER_VERTICAL);
    TextView title = label("PV5", 25, TEXT, true); header.addView(title, new LinearLayout.LayoutParams(0, -2, 1));
    connectionLabel = label("연결 확인 중", 13, MUTED, true); header.addView(connectionLabel);
    root.addView(header, params(-1, dp(46)));

    LinearLayout modeCard = column(); modeCard.setPadding(dp(17), dp(14), dp(17), dp(14)); modeCard.setBackground(round(CARD, 18));
    LinearLayout modeLine = row(); modeLine.setGravity(Gravity.CENTER_VERTICAL);
    modeLed = label("●", 16, MUTED, true); modeLine.addView(modeLed);
    modeTitle = label("차량 상태 대기", 20, TEXT, true); LinearLayout.LayoutParams mt = new LinearLayout.LayoutParams(0, -2, 1); mt.leftMargin = dp(10); modeLine.addView(modeTitle, mt);
    modeCard.addView(modeLine);
    modeDescription = label("등록된 휴대폰으로 차량 상태를 확인합니다.", 13, MUTED, false); modeDescription.setPadding(0, dp(6), 0, 0); modeCard.addView(modeDescription);
    scroll = new ScrollView(this);
    scroll.setVerticalScrollBarEnabled(false);
    content = column();
    content.setPadding(0, dp(4), 0, dp(14));
    content.addView(modeCard, params(-1, -2));

    registerButton = smallButton("휴대폰 등록", true);
    registerButton.setVisibility(View.GONE);
    registerButton.setOnClickListener(v -> findRegistration());
    addSection(registerButton);
    registrationNotice = label("", 13, MUTED, false);
    registrationNotice.setVisibility(View.GONE);
    content.addView(registrationNotice);

    statusPanel = column();
    vehicleCard = new VehicleCard(this);
    statusPanel.addView(vehicleCard, params(-1, -2));
    receivedAt = label("", 12, MUTED, false);
    receivedAt.setPadding(dp(4), dp(6), 0, dp(8));
    statusPanel.addView(receivedAt);
    Button cameras = smallButton("주차 영상", true);
    cameras.setOnClickListener(v -> chooseTab("video"));
    statusPanel.addView(cameras, params(-1, dp(50)));
    statusRows = column();
    statusRows.setPadding(0, dp(12), 0, 0);
    statusPanel.addView(statusRows, params(-1, -2));
    addSection(statusPanel);

    videoPanel = column();
    buildVideoPanel();
    addSection(videoPanel);
    mapPanel = new TripPanel(this, true, this::refreshTrips);
    historyPanel = new TripPanel(this, false, this::refreshTrips);
    addSection(mapPanel);
    addSection(historyPanel);
    settingsPanel = column();
    settingsPanel.addView(label("앱 관리  ·  1.6", 18, TEXT, true));
    updateButton = smallButton("앱 업데이트", false);
    updateButton.setOnClickListener(v -> checkAppUpdate());
    settingsPanel.addView(updateButton, spaced());
    updateStatus = label("", 13, MUTED, false);
    updateStatus.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
    settingsPanel.addView(updateStatus, spaced());

    footer = row(); footer.setGravity(Gravity.CENTER_VERTICAL);
    retryButton = smallButton("다시 연결", false); retryButton.setOnClickListener(v -> connect(true));
    footer.addView(retryButton, new LinearLayout.LayoutParams(0, dp(48), 1));
    forgetButton = smallButton("등록 해제", false);
    LinearLayout.LayoutParams fp = new LinearLayout.LayoutParams(0, dp(48), 1); fp.leftMargin = dp(8);
    footer.addView(forgetButton, fp);
    forgetButton.setOnClickListener(v -> confirmForget());
    settingsPanel.addView(footer, spaced());
    settingsPanel.addView(infoCard("주차 연결", "콤마를 이 휴대폰의 핫스팟에 연결하세요. P단 정차와 주행 보조 해제를 1분간 확인하면 연결할 수 있습니다."), spaced());
    settingsPanel.addView(infoCard("위치와 기록", "지도와 기록을 열면 콤마에 남은 최근 주행을 불러옵니다. 경로는 휴대폰에 파일로 저장하지 않으며 앱이 배경으로 가면 표시를 지웁니다."), spaced());
    addSection(settingsPanel);
    scroll.addView(content);
    root.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1));

    tabs = row();
    tabs.setPadding(dp(4), dp(4), dp(4), dp(4));
    tabs.setBackground(round(CARD_ALT, 16));
    carTab = tabLabel("차량", "status");
    mapTab = tabLabel("지도", "map");
    historyTab = tabLabel("기록", "history");
    settingsTab = tabLabel("설정", "settings");
    for (TextView tab : new TextView[]{carTab, mapTab, historyTab, settingsTab})
      tabs.addView(tab, new LinearLayout.LayoutParams(0, dp(48), 1));
    root.addView(tabs, params(-1, -2));
    host.addView(root, new FrameLayout.LayoutParams(-1, -1));
    buildFullscreenOverlay();
    styleCameraTabs(); styleFullscreenCameraButtons();
    host.addView(fullscreenOverlay, new FrameLayout.LayoutParams(-1, -1));
    setContentView(host);
    chooseTab("status");
  }

  private LinearLayout.LayoutParams spaced() {
    LinearLayout.LayoutParams lp = params(-1, -2);
    lp.topMargin = dp(12);
    return lp;
  }

  private void addSection(View view) {
    content.addView(view, spaced());
  }

  private void buildVideoPanel() {
    LinearLayout cameraRow = row(); cameraRow.setGravity(Gravity.CENTER_VERTICAL);
    TextView cameraTitle = label("카메라", 14, MUTED, true); cameraRow.addView(cameraTitle, new LinearLayout.LayoutParams(0, dp(44), 1));
    roadTab = cameraLabel("전방", "road"); wideTab = cameraLabel("광각", "wide"); driverTab = cameraLabel("실내", "driver");
    cameraRow.addView(roadTab, new LinearLayout.LayoutParams(0, dp(48), 1));
    LinearLayout.LayoutParams wp = new LinearLayout.LayoutParams(0, dp(48), 1); wp.leftMargin = dp(5); cameraRow.addView(wideTab, wp);
    LinearLayout.LayoutParams dpv = new LinearLayout.LayoutParams(0, dp(48), 1); dpv.leftMargin = dp(5); cameraRow.addView(driverTab, dpv); videoPanel.addView(cameraRow);

    preview = new FrameLayout(this); preview.setBackground(round(Color.rgb(5, 9, 11), 18));
    frameImage = new ImageView(this); frameImage.setScaleType(ImageView.ScaleType.FIT_CENTER); preview.addView(frameImage, new FrameLayout.LayoutParams(-1, -1));
    videoMessage = label("주차 상태에서만 영상을 볼 수 있습니다.\n영상 시작을 누르면 연결합니다.", 15, MUTED, true); videoMessage.setGravity(Gravity.CENTER); videoMessage.setTextAlignment(View.TEXT_ALIGNMENT_CENTER); videoMessage.setPadding(dp(22), dp(14), dp(22), dp(14)); preview.addView(videoMessage, new FrameLayout.LayoutParams(-1, -1));
    LinearLayout.LayoutParams pp = params(-1, dp(224)); pp.topMargin = dp(5); videoPanel.addView(preview, pp);
    fullscreenButton = smallButton("전체 화면", false); fullscreenButton.setContentDescription("카메라 영상을 전체 화면으로 보기"); fullscreenButton.setVisibility(View.GONE);
    FrameLayout.LayoutParams fullParams = new FrameLayout.LayoutParams(-2, dp(48), Gravity.RIGHT | Gravity.TOP); fullParams.setMargins(0, dp(8), dp(8), 0); preview.addView(fullscreenButton, fullParams);
    fullscreenButton.setOnClickListener(v -> setFullscreen(!fullscreen));
    videoStatus = label("영상 대기", 13, MUTED, false); videoStatus.setPadding(dp(2), dp(8), 0, dp(2)); videoPanel.addView(videoStatus);
    LinearLayout audioRow = row(); audioRow.setGravity(Gravity.CENTER_VERTICAL);
    audioIndicator = label("차내 오디오 꺼짐", 13, MUTED, false);
    audioRow.addView(audioIndicator, new LinearLayout.LayoutParams(0, dp(44), 1));
    audioButton = smallButton("오디오 음소거", false); audioButton.setVisibility(View.GONE);
    audioButton.setContentDescription("차내 오디오 음소거 또는 다시 재생");
    audioButton.setOnClickListener(v -> toggleAudioMute()); audioRow.addView(audioButton);
    videoPanel.addView(audioRow);
    streamButton = smallButton("영상 시작", true);
    LinearLayout.LayoutParams sp = params(-1, dp(52));
    sp.topMargin = dp(8);
    videoPanel.addView(streamButton, videoPanel.indexOfChild(preview), sp);
    streamButton.setOnClickListener(v -> { if (streamWanted) stopStream("영상 연결을 종료했습니다.", true); else startStream(); });
  }

  private void buildFullscreenOverlay() {
    fullscreenOverlay = new FrameLayout(this);
    fullscreenOverlay.setBackgroundColor(Color.BLACK);
    fullscreenOverlay.setVisibility(View.GONE);
    fullscreenControls = row(); fullscreenControls.setGravity(Gravity.CENTER_VERTICAL);
    fullscreenControls.setPadding(dp(6), dp(4), dp(6), dp(4));
    fullscreenControls.setBackgroundColor(Color.argb(210, 10, 16, 19));
    fullRoadButton = fullscreenCameraButton("전방", "road");
    fullWideButton = fullscreenCameraButton("광각", "wide");
    fullDriverButton = fullscreenCameraButton("실내", "driver");
    fullAudioButton = smallButton("음소거", false); fullAudioButton.setVisibility(View.GONE);
    fullAudioButton.setContentDescription("차내 오디오 음소거 또는 다시 재생");
    fullAudioButton.setOnClickListener(v -> toggleAudioMute());
    fullExitButton = smallButton("닫기", false); fullExitButton.setContentDescription("전체 화면을 닫고 이전 화면으로 돌아가기");
    fullExitButton.setOnClickListener(v -> setFullscreen(false));
    addOverlayButton(fullRoadButton, false); addOverlayButton(fullWideButton, true);
    addOverlayButton(fullDriverButton, true); addOverlayButton(fullAudioButton, true); addOverlayButton(fullExitButton, true);
    FrameLayout.LayoutParams controls = new FrameLayout.LayoutParams(-1, -2, Gravity.TOP | Gravity.CENTER_HORIZONTAL);
    fullscreenOverlay.addView(fullscreenControls, controls);
  }

  private Button fullscreenCameraButton(String label, String selectedCamera) {
    Button button = smallButton(label, false);
    button.setContentDescription(label + " 카메라 선택");
    button.setSelected(selectedCamera.equals(camera));
    button.setOnClickListener(v -> selectCamera(selectedCamera, label));
    return button;
  }

  private void addOverlayButton(Button button, boolean margin) {
    LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(0, dp(48), 1);
    if (margin) params.leftMargin = dp(4);
    fullscreenControls.addView(button, params);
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
    final boolean includeDetails = "status".equals(activeTab);
    io.execute(() -> {
      Exception failure = null; JSONObject data = null;
      try { client.connect(); data = client.status(includeDetails); } catch (Exception e) { failure = e; }
      final Exception error = failure; final JSONObject result = data;
      main.post(() -> {
        busy.set(false);
        if (!resumed || epoch != lifecycle) return;
        if (error != null) { onConnectionFailure(error); return; }
        showConnectedStatus(result, includeDetails);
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
    if (!busy.compareAndSet(false, true)) {
      if (selectedCamera.equals(pendingCameraSwitch)) main.postDelayed(() -> startSelectedCameraWhenIdle(selectedCamera, epoch, streamRequestGeneration), 100);
      return;
    }
    pendingCameraSwitch = null;
    streamWanted = true;
    final long requestGeneration = ++streamRequestGeneration;
    streamOpenInFlight = true;
    videoStatus.setText("카메라 연결 중…"); videoMessage.setText("첫 화면을 기다리고 있습니다.");
    streamButton.setText("영상 종료");
    io.execute(() -> {
      String token = null; Exception error = null;
      try { token = client.start(selectedCamera); } catch (Exception e) { error = e; }
      final String result = token; final Exception failure = error;
      main.post(() -> {
        busy.set(false);
        streamOpenInFlight = false;
        boolean current = resumed && epoch == lifecycle && "video".equals(activeTab) && selectedCamera.equals(camera) && requestGeneration == streamRequestGeneration;
        if (!current) { if (result != null) queueStop(result); resumePendingCameraSwitch(); return; }
        if (failure != null || result == null || result.isEmpty()) { streamWanted = false; streamButton.setText("영상 시작"); videoStatus.setText("영상 연결에 실패했습니다. 연결을 다시 확인해 주세요."); resumePendingCameraSwitch(); return; }
        viewToken = result; streaming = true; lastFrameAtMs = 0; streamButton.setText("영상 종료"); fullscreenButton.setVisibility(View.VISIBLE); videoStatus.setText("화면 준비 중"); main.removeCallbacks(framePoll); main.post(framePoll);
        if ("driver".equals(selectedCamera)) {
          audioMuted = false; audioUnsupported = false; showAudioControls(true); startAudio(result);
        } else {
          showAudioControls(false);
        }
      });
    });
  }

  private void stopStream(String message, boolean notifyServer) {
    stopStream(message, notifyServer, true);
  }

  private void stopStream(String message, boolean notifyServer, boolean leaveFullscreen) {
    streamRequestGeneration++;
    stopAudio("차내 오디오 종료", true);
    if (leaveFullscreen) { pendingCameraSwitch = null; streamWanted = false; }
    main.removeCallbacks(framePoll);
    String old = viewToken; viewToken = null; streaming = false;
    lastFrameAtMs = 0;
    if (streamButton != null) streamButton.setText("영상 시작");
    if (fullscreenButton != null) fullscreenButton.setVisibility(View.GONE);
    if (videoStatus != null) videoStatus.setText(message);
    if (frameImage != null) { frameImage.setImageDrawable(null); frameImage.setVisibility(View.GONE); }
    if (videoMessage != null) { videoMessage.setText(message); videoMessage.setVisibility(View.VISIBLE); }
    if (fullscreen && leaveFullscreen) setFullscreen(false);
    if (notifyServer && old != null) queueStop(old);
  }

  private void toggleAudioMute() {
    if (audioActive) {
      audioMuted = true;
      stopAudio("차내 오디오 음소거", false);
    } else if (streaming && "driver".equals(camera) && viewToken != null) {
      audioMuted = false; audioUnsupported = false;
      startAudio(viewToken);
    }
    updateAudioControls();
  }

  private void showAudioControls(boolean visible) {
    if (audioIndicator == null) return;
    audioIndicator.setVisibility(visible ? View.VISIBLE : View.GONE);
    audioButton.setVisibility(visible ? View.VISIBLE : View.GONE);
    if (fullAudioButton != null) fullAudioButton.setVisibility(visible && fullscreen ? View.VISIBLE : View.GONE);
    if (!visible) {
      audioIndicator.setText("차내 오디오 꺼짐");
      audioMuted = false; audioUnsupported = false;
    }
    updateAudioControls();
  }

  private void updateAudioControls() {
    if (audioButton == null) return;
    String label = audioMuted ? "오디오 켜기" : (audioUnsupported ? "다시 시도" : "오디오 음소거");
    audioButton.setText(label);
    audioButton.setContentDescription(audioMuted ? "차내 오디오 다시 재생" : "차내 오디오 음소거 또는 다시 재생");
    if (fullAudioButton != null) {
      fullAudioButton.setText(audioMuted ? "오디오 켜기" : (audioUnsupported ? "다시 시도" : "음소거"));
      fullAudioButton.setVisibility(audioIndicator != null && audioIndicator.getVisibility() == View.VISIBLE && fullscreen ? View.VISIBLE : View.GONE);
    }
  }

  private void startAudio(String token) {
    if (!resumed || !streaming || !"driver".equals(camera) || !"video".equals(activeTab) || audioMuted || audioActive) return;
    audioActive = true; audioUnsupported = false;
    final long generation = ++audioGeneration;
    final long session = audioSessionId = client.openAudioSession();
    final String selectedView = token;
    audioIndicator.setText("차내 오디오 연결 중"); updateAudioControls();
    audioIo.execute(() -> {
      AudioTrack track = null;
      try {
        while (generation == audioGeneration) {
          byte[] pcm = client.audio(selectedView, session);
          if (generation != audioGeneration) break;
          if (pcm == null) {
            Thread.sleep(50);
            continue;
          }
          if (track == null) {
            int minimum = AudioTrack.getMinBufferSize(16000, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT);
            if (minimum <= 0) throw new IOException("차내 오디오 출력을 초기화하지 못했습니다.");
            track = new AudioTrack.Builder()
                .setAudioAttributes(new AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
                .setAudioFormat(new AudioFormat.Builder().setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(16000).setChannelMask(AudioFormat.CHANNEL_OUT_MONO).build())
                .setBufferSizeInBytes(Math.max(minimum, 3200))
                .setTransferMode(AudioTrack.MODE_STREAM).build();
            if (track.getState() != AudioTrack.STATE_INITIALIZED) throw new IOException("차내 오디오 출력을 시작하지 못했습니다.");
            activeAudioTrack = track;
            track.play();
          }
          int offset = 0;
          while (offset < pcm.length && generation == audioGeneration) {
            int written = track.write(pcm, offset, pcm.length - offset, AudioTrack.WRITE_BLOCKING);
            if (written <= 0) throw new IOException("차내 오디오 재생을 중단했습니다.");
            offset += written;
          }
          if (offset == pcm.length && track.getPlayState() == AudioTrack.PLAYSTATE_PLAYING) main.post(() -> {
            if (generation == audioGeneration && audioActive && audioIndicator != null)
              audioIndicator.setText("차내 오디오 재생 중");
          });
        }
      } catch (HotspotClient.AudioUnsupportedException error) {
        main.post(() -> finishAudio(generation, "차량 서버가 차내 오디오를 지원하지 않습니다."));
      } catch (InterruptedException error) {
        Thread.currentThread().interrupt();
      } catch (IOException | RuntimeException error) {
        main.post(() -> finishAudio(generation, "차내 오디오 연결이 종료되었습니다."));
      } finally {
        if (track != null) {
          try { track.pause(); track.flush(); track.stop(); } catch (IllegalStateException ignored) { }
          track.release();
        }
        if (activeAudioTrack == track) activeAudioTrack = null;
      }
    });
  }

  private void finishAudio(long generation, String message) {
    if (generation != audioGeneration) return;
    long session = audioSessionId; audioSessionId = 0;
    audioActive = false; audioUnsupported = true;
    if (session != 0 && client != null) client.cancelAudioSession(session);
    AudioTrack track = activeAudioTrack;
    if (track != null) {
      try { track.pause(); track.flush(); track.stop(); } catch (IllegalStateException ignored) { }
    }
    audioIndicator.setText(message); updateAudioControls();
  }

  private void stopAudio(String message, boolean hide) {
    audioGeneration++;
    long session = audioSessionId; audioSessionId = 0;
    audioActive = false;
    if (session != 0 && client != null) client.cancelAudioSession(session);
    AudioTrack track = activeAudioTrack;
    if (track != null) {
      try { track.pause(); track.flush(); track.stop(); } catch (IllegalStateException ignored) { }
    }
    if (audioIndicator != null) {
      audioIndicator.setText(message);
      if (hide) showAudioControls(false);
      else updateAudioControls();
    }
  }

  private void queueStop(String token) {
    if (client != null) io.execute(() -> { try { client.stop(token); } catch (Exception ignored) {} });
  }

  private boolean tripTab() {
    return "map".equals(activeTab) || "history".equals(activeTab);
  }

  private void chooseTab(String tab) {
    if (tab.equals(activeTab)) { scroll.scrollTo(0, 0); return; }
    boolean wasVideo = "video".equals(activeTab);
    activeTab = tab;
    if (!"settings".equals(tab) && updateStep == UPDATE_READY) finishUpdate("앱 업데이트를 취소했습니다.");
    if (wasVideo) {
      cancelPendingStart(null);
      stopStream("영상 시작을 누르면 연결합니다.", true);
    }
    boolean video = "video".equals(tab), status = "status".equals(tab);
    videoPanel.setVisibility(video ? View.VISIBLE : View.GONE);
    statusPanel.setVisibility(status ? View.VISIBLE : View.GONE);
    mapPanel.setVisibility("map".equals(tab) ? View.VISIBLE : View.GONE);
    historyPanel.setVisibility("history".equals(tab) ? View.VISIBLE : View.GONE);
    settingsPanel.setVisibility("settings".equals(tab) ? View.VISIBLE : View.GONE);
    styleTab(carTab, video || status);
    styleTab(mapTab, "map".equals(tab));
    styleTab(historyTab, "history".equals(tab));
    styleTab(settingsTab, "settings".equals(tab));
    if (status) {
      showingLastStatusReceipt = latestStatus != null;
      renderGroups(latestStatus);
    }
    if (tripTab()) {
      renderTrips();
      if (!tripsRequested) refreshTrips();
    }
    updateControls();
    scroll.scrollTo(0, 0);
    if (resumed && connected) { main.removeCallbacks(statusPoll); main.post(statusPoll); }
  }

  private void clearTrips() {
    tripGeneration++;
    tripData = null;
    tripNotice = null;
    tripsLoading = tripsRequested = false;
    mapPanel.bind(null, false, "주차 연결 후 확인할 수 있습니다.");
    historyPanel.bind(null, false, "주차 연결 후 확인할 수 있습니다.");
  }

  private void renderTrips() {
    if (!tripTab()) return;
    TripPanel panel = "map".equals(activeTab) ? mapPanel : historyPanel;
    panel.bind(tripData, tripsLoading, connected && statusParked ? tripNotice : "주차 연결 후 확인할 수 있습니다.");
  }

  private void refreshTrips() {
    if (!tripTab() || !resumed || !connected || !statusParked || tripsLoading) return;
    tripsRequested = tripsLoading = true;
    tripNotice = null;
    renderTrips();
    fetchTrips(lifecycle, ++tripGeneration);
  }

  private void fetchTrips(long epoch, long generation) {
    if (!resumed || epoch != lifecycle || generation != tripGeneration) return;
    if (!tripTab() || !connected || !statusParked) {
      tripsLoading = tripsRequested = false;
      return;
    }
    if (!busy.compareAndSet(false, true)) {
      main.postDelayed(() -> fetchTrips(epoch, generation), 150);
      return;
    }
    io.execute(() -> {
      JSONObject result = null;
      String notice = null;
      try { result = client.trips(); }
      catch (HotspotClient.TripUnavailableException ex) { notice = ex.getMessage(); }
      catch (IOException | RuntimeException ex) {
        notice = "주행 기록을 가져오지 못했습니다. 콤마 업데이트와 주차 연결을 확인한 뒤 다시 시도해 주세요.";
      }
      final JSONObject response = result;
      final String failure = notice;
      main.post(() -> {
        busy.set(false);
        if (!resumed || epoch != lifecycle || generation != tripGeneration || !connected || !statusParked) return;
        tripsLoading = false;
        if (response != null) tripData = response;
        tripNotice = failure != null && tripData != null ? failure + " 이전 조회 결과입니다." : failure;
        renderTrips();
        main.removeCallbacks(statusPoll);
        main.post(statusPoll);
      });
    });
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
    modeTitle.setText(headline); modeDescription.setText(showingLastStatusReceipt && "status".equals(activeTab) ? detail + " 표시 항목은 마지막 수신값이며, 주차 확인 전에는 영상을 사용할 수 없습니다." : detail); modeTitle.setTextColor("unavailable".equals(mode) ? RED : TEXT);
    if (!statusParked && streaming) stopStream("주차 상태가 아니어서 영상을 종료했습니다.", true);
    if ("status".equals(activeTab)) renderGroups(latestStatus);
  }

  private void renderGroups(JSONObject data) {
    if (statusPanel == null) return;
    vehicleCard.bind(data, showingLastStatusReceipt || (!connected && data != null));
    receivedAt.setText(data == null ? "차량 신호 대기 중" :
        "상세 정보 수신  " + android.text.format.DateFormat.format("HH:mm:ss", lastStatusTime)
        + (showingLastStatusReceipt ? "  ·  이전 수신값" : ""));
    statusRows.removeAllViews();
    if (showingLastStatusReceipt) statusRows.addView(infoCard("마지막 수신값", "연결이 복구될 때까지 보존한 이전 표시입니다. 현재 주차 상태 확인에는 사용하지 않습니다."));
    if (data == null) return;
    JSONArray groups = data.optJSONArray("groups");
    if (groups == null || groups.length() == 0) { statusRows.addView(infoCard("차량 상태", "표시할 최신 정보가 없습니다.")); return; }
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
      LinearLayout.LayoutParams cp = params(-1, -2); cp.topMargin = dp(i == 0 ? 0 : 10); statusRows.addView(card, cp);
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

  private boolean canCheckUpdate() {
    return resumed && connected && statusParked && "settings".equals(activeTab) &&
        !streaming && !streamWanted && !streamOpenInFlight && !pendingStart && pendingCameraSwitch == null;
  }

  private void updateControls() {
    if (updateButton == null) return;
    boolean enabled = canCheckUpdate() && !updateChecking && updateStep == 0;
    updateButton.setEnabled(enabled);
    updateButton.setAlpha(enabled ? 1f : 0.5f);
    if (updateStatus.length() == 0 && !enabled && !updateChecking && updateStep == 0)
      updateStatus.setHint("차량에 연결한 뒤 주차 상태에서 사용할 수 있습니다.");
    else
      updateStatus.setHint("");
  }

  private void checkAppUpdate() {
    if (!canCheckUpdate() || updateChecking || updateStep != 0) return;
    updateChecking = true;
    updateStatus.setText("차량에서 앱 업데이트를 확인하는 중…");
    updateControls();
    runUpdateCheck(lifecycle);
  }

  private void runUpdateCheck(long epoch) {
    if (epoch != lifecycle || !canCheckUpdate()) {
      updateChecking = false;
      finishUpdate("앱 업데이트 확인을 취소했습니다.");
      return;
    }
    if (!busy.compareAndSet(false, true)) {
      main.postDelayed(() -> runUpdateCheck(epoch), 100);
      return;
    }
    io.execute(() -> {
      File file = null;
      String error = null;
      long baseVersion = 0;
      try {
        baseVersion = AppUpdate.installedVersion(getApplicationContext());
        file = client.downloadUpdate();
      } catch (IOException e) {
        error = e.getMessage();
      } catch (RuntimeException e) {
        error = "앱 업데이트를 확인하지 못했습니다.";
      }
      final File result = file;
      final String failure = error;
      final long installed = baseVersion;
      // Delivery also cleans up the staging file if the Activity was stopped or destroyed.
      new Handler(Looper.getMainLooper()).post(() -> {
        busy.set(false);
        updateChecking = false;
        if (isDestroyed() || isFinishing() || epoch != lifecycle || !canCheckUpdate()) {
          if (result != null) result.delete();
          if (!isDestroyed() && !isFinishing()) finishUpdate("앱 업데이트 확인을 취소했습니다.");
          return;
        }
        if (result == null) {
          finishUpdate(failure == null ? "설치할 새 앱 버전이 없습니다." : failure);
          return;
        }
        stagedUpdate = result;
        updateBaseVersion = installed;
        openUpdateInstaller();
      });
    });
  }

  @SuppressWarnings("deprecation")
  private void openUpdateInstaller() {
    if (stagedUpdate == null || !stagedUpdate.isFile()) {
      finishUpdate("검증한 업데이트 파일을 찾을 수 없습니다. 다시 확인해 주세요.");
      return;
    }
    try {
      if (AppUpdate.installedVersion(this) != updateBaseVersion) {
        finishUpdate("설치된 앱 버전이 바뀌었습니다. 업데이트를 다시 확인해 주세요.");
        return;
      }
      if (!getPackageManager().canRequestPackageInstalls()) {
        if (updateStep == UPDATE_READY) {
          finishUpdate("이 앱의 설치 권한이 허용되지 않았습니다.");
          return;
        }
        updateStep = UPDATE_PERMISSION;
        updateStatus.setText("설정에서 이 앱의 설치 허용을 켜고 돌아오세요.");
        Intent settings = new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
            Uri.fromParts("package", getPackageName(), null));
        startActivityForResult(settings, UPDATE_PERMISSION);
      } else {
        Intent install = new Intent(Intent.ACTION_INSTALL_PACKAGE)
            .setDataAndType(UpdateApkProvider.uri(this, stagedUpdate), UpdateApkProvider.MIME)
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            .putExtra(Intent.EXTRA_RETURN_RESULT, true);
        List<ResolveInfo> installers = getPackageManager().queryIntentActivities(install,
            PackageManager.MATCH_DEFAULT_ONLY | PackageManager.MATCH_SYSTEM_ONLY);
        if (installers.isEmpty()) {
          finishUpdate("Android 앱 설치 화면을 찾을 수 없습니다.");
          return;
        }
        ResolveInfo installer = installers.get(0);
        install.setComponent(new ComponentName(installer.activityInfo.packageName, installer.activityInfo.name));
        updateStep = UPDATE_INSTALLER;
        updateStatus.setText("Android 설치 화면에서 업데이트를 확인해 주세요.");
        startActivityForResult(install, UPDATE_INSTALLER);
      }
      updateControls();
    } catch (IOException | RuntimeException e) {
      finishUpdate("Android 앱 설치 화면을 열지 못했습니다.");
    }
  }

  @Override protected void onActivityResult(int request, int result, Intent data) {
    super.onActivityResult(request, result, data);
    if (request == UPDATE_PERMISSION && updateStep == UPDATE_PERMISSION) {
      if (getPackageManager().canRequestPackageInstalls()) {
        updateStep = UPDATE_READY;
        updateStatus.setText("차량 주차 상태를 확인한 뒤 설치를 계속합니다.");
      } else {
        finishUpdate("이 앱의 설치 권한이 허용되지 않았습니다.");
      }
    } else if (request == UPDATE_INSTALLER && updateStep == UPDATE_INSTALLER) {
      finishUpdate(result == RESULT_OK ? "앱 업데이트를 완료했습니다." : "앱 설치가 취소되었거나 완료되지 않았습니다.");
    }
  }

  private void finishUpdate(String message) {
    if (stagedUpdate != null) {
      revokeUriPermission(UpdateApkProvider.uri(this, stagedUpdate), Intent.FLAG_GRANT_READ_URI_PERMISSION);
      stagedUpdate.delete();
      stagedUpdate = null;
    }
    updateStep = 0;
    updateStatus.setText(message);
    updateControls();
  }

  private void renderRegistration() {
    if (updateStep == UPDATE_READY) finishUpdate("차량 연결 후 다시 업데이트해 주세요.");
    connected = false; statusParked = false; latestStatus = null; showingLastStatusReceipt = false; stopStream("휴대폰을 등록한 뒤 차량에 연결하세요.", true);
    clearTrips();
    renderGroups(null);
    registrationNotice.setText("");
    registrationNotice.setVisibility(View.VISIBLE);
    setConnection("휴대폰 등록 필요", false); modeTitle.setText("안전한 연결 준비"); modeDescription.setText("콤마를 이 휴대폰의 핫스팟에 연결하고 차량에서 등록을 시작하세요.");
    videoMessage.setText("콤마를 휴대폰 핫스팟에 연결한 뒤 등록해 주세요."); videoStatus.setText("차량을 찾을 준비가 되었습니다.");
    if (registerButton != null) { registerButton.setEnabled(true); registerButton.setText("휴대폰 등록"); registerButton.setVisibility(View.VISIBLE); }
    if (retryButton != null) retryButton.setEnabled(false);
    if (forgetButton != null) forgetButton.setEnabled(false);
  }

  private void findRegistration() {
    if (!resumed || client == null || registrationDialogShowing || !busy.compareAndSet(false, true)) return;
    final long epoch = lifecycle;
    registerButton.setEnabled(false);
    registrationNotice.setText("핫스팟에서 등록 정보를 찾는 중…");
    io.execute(() -> {
      String fingerprint = null; Exception failure = null;
      try { fingerprint = client.findRegistration(); } catch (Exception e) { failure = e; }
      final String found = fingerprint; final Exception error = failure;
      main.post(() -> {
        busy.set(false);
        if (registerButton != null) registerButton.setEnabled(true);
        if (!resumed || epoch != lifecycle || isFinishing()) return;
        if (error != null || found == null) {
          registrationNotice.setText(error == null ? "차량 등록 정보를 찾지 못했습니다." : usefulRegistrationError(error));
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
        .setNegativeButton("취소", (d, w) -> { registrationDialogShowing = false; if (resumed && epoch == lifecycle) registrationNotice.setText("등록을 취소했습니다. 차량을 다시 찾을 수 있습니다."); })
        .setPositiveButton("같음 · 등록", null).create();
    registrationDialog = dialog;
    dialog.setOnCancelListener(d -> { registrationDialogShowing = false; });
    dialog.setOnDismissListener(d -> { registrationDialogShowing = false; });
    dialog.setOnShowListener(d -> dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
      if (!resumed || epoch != lifecycle || !busy.compareAndSet(false, true)) return;
      dialog.getButton(AlertDialog.BUTTON_POSITIVE).setEnabled(false);
      dialog.getButton(AlertDialog.BUTTON_NEGATIVE).setEnabled(false);
      registrationNotice.setText("차량 등록을 확인하는 중…");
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
            registrationNotice.setText(usefulRegistrationError(error));
            return;
          }
          dialog.dismiss(); registrationDialog = null; registrationKnown = true;
          registrationNotice.setText("휴대폰 등록 완료 · 차량 상태를 확인합니다."); loadStatusWithCurrentSession();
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
      boolean includeDetails = "status".equals(activeTab);
      try { result = client.status(includeDetails); } catch (Exception e) { failure = e; }
      final JSONObject data = result; final Exception error = failure;
      main.post(() -> {
        busy.set(false);
        if (!resumed || epoch != lifecycle) return;
        if (error != null) { onConnectionFailure(error); return; }
        showConnectedStatus(data, includeDetails);
        videoStatus.setText("차량 등록 및 연결이 완료되었습니다.");
        main.removeCallbacks(statusPoll); main.post(statusPoll);
      });
    });
  }

  private void showConnectedStatus(JSONObject data, boolean includeDetails) {
    if (data == null) {
      onConnectionFailure(new IllegalStateException("차량 상태 응답이 비어 있습니다."));
      return;
    }
    connected = true;
    registrationNotice.setVisibility(View.GONE);
    JSONArray groups = data.optJSONArray("groups");
    boolean hasRows = groups != null && groups.length() > 0;
    if (hasRows && (includeDetails || latestStatus == null)) {
      latestStatus = data;
      lastStatusTime = System.currentTimeMillis();
    }
    showingLastStatusReceipt = latestStatus != null && (!includeDetails || !hasRows || "unavailable".equals(data.optString("mode")));
    renderStatus(data);
    setConnection("차량에 연결됨", true);
    if (!statusParked) clearTrips();
    else if (tripTab() && !tripsRequested) refreshTrips();
    if (updateStep == UPDATE_READY) {
      if (canCheckUpdate()) openUpdateInstaller();
      else finishUpdate("주차 상태에서 다시 업데이트해 주세요.");
    }
  }

  private void confirmForget() {
    new AlertDialog.Builder(this).setTitle("휴대폰 등록 해제")
        .setMessage("이 기기에 저장된 차량 등록 정보를 지울까요? 다시 연결하려면 차량에서 새 등록을 진행해야 합니다.")
        .setNegativeButton("취소", (d, w) -> {}).setPositiveButton("등록 해제", (d, w) -> forgetNow()).show();
  }

  private void forgetNow() {
    if (!busy.compareAndSet(false, true)) { updateStatus.setText("연결 작업이 끝난 뒤 다시 시도해 주세요."); return; }
    stopStream("등록 해제 중…", true);
    clearTrips();
    connected = false;
    final long epoch = lifecycle;
    io.execute(() -> {
      Exception failure = null; try { client.forget(); } catch (Exception e) { failure = e; }
      final Exception error = failure;
      main.post(() -> { busy.set(false); if (!resumed || epoch != lifecycle) return; if (error != null) updateStatus.setText("등록 정보를 지우지 못했습니다."); else { registrationKnown = false; renderRegistration(); } });
    });
  }

  private void onConnectionFailure(Exception e) {
    cancelPendingStart("연결이 끊겨 영상 시작을 취소했습니다.");
    stopStream("연결이 끊겨 영상을 종료했습니다.", true);
    connected = false; statusParked = false;
    clearTrips();
    boolean expired = e instanceof HotspotClient.RegistrationExpiredException;
    if (expired) { latestStatus = null; showingLastStatusReceipt = false; registrationKnown = false; client.forget(); renderGroups(null); }
    else if (latestStatus != null) showingLastStatusReceipt = true;
    modeTitle.setText(expired ? "등록 확인 필요" : (latestStatus == null ? "차량 연결 대기" : "상태 재확인 중")); modeDescription.setText(expired ? "차량 등록이 만료되었습니다. 다시 등록해 주세요." : "연결을 복구하는 동안 마지막 상태 표시를 유지합니다. 영상은 사용할 수 없습니다.");
    if (updateStep == UPDATE_READY) finishUpdate("차량 연결이 끊겼습니다. 다시 업데이트해 주세요.");
    setConnection("연결 끊김", false); videoStatus.setText("자동 연결을 다시 시도합니다. 차량이 휴대폰 핫스팟에 연결되어 있는지 확인해 주세요.");
    if (registerButton != null) registerButton.setVisibility(View.GONE);
    if (retryButton != null) retryButton.setEnabled(true);
    if (forgetButton != null) forgetButton.setEnabled(true);
    if (frameImage != null) { frameImage.setImageDrawable(null); frameImage.setVisibility(View.GONE); }
    if (videoMessage != null) { videoMessage.setText("콤마가 이 휴대폰의 핫스팟에 연결되면 다시 찾습니다."); videoMessage.setVisibility(View.VISIBLE); }
    if ("status".equals(activeTab)) renderGroups(latestStatus);
    if (expired) { renderRegistration(); return; }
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
    TextView t = label(text, 13, TEXT, true); t.setGravity(Gravity.CENTER); t.setContentDescription(text + " 카메라 선택"); t.setFocusable(true); t.setClickable(true); t.setBackground(round(value.equals(camera) ? MINT : CARD_ALT, 12));
    t.setOnClickListener(v -> {
      if (value.equals(camera)) return;
      selectCamera(value, text);
    }); return t;
  }
  private void selectCamera(String value, String label) {
    if (value.equals(camera)) return;
    boolean restart = streamWanted && statusParked && connected;
    if (pendingStart) cancelPendingStart("카메라가 바뀌어 영상 시작을 취소했습니다.");
    if (streaming || streamOpenInFlight || pendingCameraSwitch != null) stopStream("카메라를 전환하는 중…", true, false);
    camera = value; styleCameraTabs(); styleFullscreenCameraButtons();
    if (restart && connected && statusParked && resumed && "video".equals(activeTab)) {
      pendingCameraSwitch = value;
      videoStatus.setText(label + " 카메라로 전환 중…");
      startSelectedCameraWhenIdle(value, lifecycle, streamRequestGeneration);
    }
  }
  private void styleCameraTabs() { styleCamera(roadTab, "road"); styleCamera(wideTab, "wide"); styleCamera(driverTab, "driver"); }
  private void styleCamera(TextView tab, String value) { if (tab != null) { boolean selected = value.equals(camera); tab.setBackground(round(selected ? MINT : CARD_ALT, 12)); tab.setSelected(selected); tab.setContentDescription(tab.getText() + " 카메라" + (selected ? " 선택됨" : " 선택")); } }
  private void styleFullscreenCameraButtons() {
    styleOverlayCamera(fullRoadButton, "road"); styleOverlayCamera(fullWideButton, "wide"); styleOverlayCamera(fullDriverButton, "driver");
  }
  private void styleOverlayCamera(Button button, String value) {
    if (button == null) return;
    boolean selected = value.equals(camera); button.setSelected(selected);
    button.setTextColor(selected ? Color.rgb(5, 31, 27) : TEXT);
    button.setBackground(round(selected ? MINT : CARD_ALT, 12));
    String label = "road".equals(value) ? "전방" : ("wide".equals(value) ? "광각" : "실내");
    button.setContentDescription(label + " 카메라" + (selected ? " 선택됨" : " 선택"));
  }
  private void setFullscreen(boolean enabled) {
    if (fullscreen == enabled) return;
    if (enabled && !streaming) return;
    fullscreen = enabled;
    fullscreenButton.setVisibility(enabled ? View.GONE : (streaming ? View.VISIBLE : View.GONE));
    if (enabled) {
      fullscreenButton.setVisibility(View.GONE);
      ((android.view.ViewGroup) preview.getParent()).removeView(preview);
      fullscreenOverlay.addView(preview, 0, new FrameLayout.LayoutParams(-1, -1));
      root.setVisibility(View.GONE); fullscreenOverlay.setVisibility(View.VISIBLE); styleFullscreenCameraButtons();
    } else {
      ((android.view.ViewGroup) preview.getParent()).removeView(preview);
      LinearLayout.LayoutParams previewParams = new LinearLayout.LayoutParams(-1, dp(224)); previewParams.topMargin = dp(5);
      videoPanel.addView(preview, Math.min(2, videoPanel.getChildCount()), previewParams);
      fullscreenOverlay.setVisibility(View.GONE); root.setVisibility(View.VISIBLE);
      fullscreenButton.setVisibility(streamWanted ? View.VISIBLE : View.GONE);
    }
    updateAudioControls();
    Window w = getWindow();
    if (android.os.Build.VERSION.SDK_INT >= 30) {
      w.getInsetsController().setSystemBarsBehavior(android.view.WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
      if (enabled) w.getInsetsController().hide(WindowInsets.Type.systemBars()); else w.getInsetsController().show(WindowInsets.Type.systemBars());
    } else {
      w.getDecorView().setSystemUiVisibility(enabled ? (View.SYSTEM_UI_FLAG_FULLSCREEN | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY) : View.SYSTEM_UI_FLAG_VISIBLE);
    }
  }
  private void startSelectedCameraWhenIdle(String selectedCamera, long epoch, long switchGeneration) {
    if (!resumed || epoch != lifecycle || switchGeneration != streamRequestGeneration || !selectedCamera.equals(camera) || pendingCameraSwitch == null || !connected || !statusParked || !"video".equals(activeTab)) return;
    if (busy.get()) { main.postDelayed(() -> startSelectedCameraWhenIdle(selectedCamera, epoch, switchGeneration), 100); return; }
    beginStream(selectedCamera, epoch);
  }

  private void resumePendingCameraSwitch() {
    String selected = pendingCameraSwitch;
    if (selected != null) startSelectedCameraWhenIdle(selected, lifecycle, streamRequestGeneration);
  }
  @Override public void onBackPressed() { if (fullscreen) setFullscreen(false); else if ("video".equals(activeTab)) chooseTab("status"); else super.onBackPressed(); }
  private void styleTab(TextView view, boolean selected) { if (view != null) { view.setSelected(selected); view.setBackground(round(selected ? CARD : Color.TRANSPARENT, 13)); view.setTextColor(selected ? MINT : MUTED); } }
  private void setConnection(String text, boolean online) {
    if (modeLed != null) modeLed.setTextColor(online ? MINT : MUTED);
    if (connectionLabel != null) {
      connectionLabel.setText((online ? "●  " : "○  ") + text);
      connectionLabel.setTextColor(online ? MINT : MUTED);
    }
    updateControls();
  }
  private TextView label(String text, int size, int color, boolean bold) { TextView v = new TextView(this); v.setText(text); v.setTextSize(size); v.setTextColor(color); if (bold) v.setTypeface(Typeface.DEFAULT, Typeface.BOLD); v.setIncludeFontPadding(true); return v; }
  private Button smallButton(String text, boolean primary) { Button b = new Button(this); b.setText(text); b.setAllCaps(false); b.setTextSize(14); b.setMinHeight(dp(48)); b.setTextColor(primary ? Color.rgb(5, 31, 27) : TEXT); b.setBackground(round(primary ? MINT : CARD_ALT, 15)); b.setPadding(dp(14), 0, dp(14), 0); return b; }
  private LinearLayout row() { LinearLayout l = new LinearLayout(this); l.setOrientation(LinearLayout.HORIZONTAL); return l; }
  private LinearLayout column() { LinearLayout l = new LinearLayout(this); l.setOrientation(LinearLayout.VERTICAL); return l; }
  private TextView infoCard(String title, String body) { TextView t = label(title + "\n" + body, 14, MUTED, false); t.setPadding(dp(15), dp(14), dp(15), dp(14)); t.setBackground(round(CARD, 16)); return t; }
  private GradientDrawable round(int color, int radius) { GradientDrawable d = new GradientDrawable(); d.setColor(color); d.setCornerRadius(dp(radius)); return d; }
  private LinearLayout.LayoutParams params(int width, int height) { return new LinearLayout.LayoutParams(width, height); }
  private int dp(int px) { return Math.round(px * getResources().getDisplayMetrics().density); }
}
