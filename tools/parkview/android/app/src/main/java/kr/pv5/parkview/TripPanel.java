package kr.pv5.parkview;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.PopupMenu;
import android.widget.TextView;
import org.json.JSONArray;
import org.json.JSONObject;

import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Date;
import java.util.List;
import java.util.Locale;

final class TripPanel extends LinearLayout {
  private static final int CARD = Color.rgb(20, 29, 33);
  private static final int CONTROL = Color.rgb(27, 39, 43);
  private static final int TEXT = Color.rgb(241, 247, 245);
  private static final int MUTED = Color.rgb(162, 180, 176);
  private static final int MINT = Color.rgb(91, 213, 189);
  private static final int BLUE = Color.rgb(142, 193, 255);
  private static final int AMBER = Color.rgb(255, 204, 134);
  private static final int RED = Color.rgb(255, 135, 135);
  private final boolean map;
  private final Button refresh;
  private final TextView status;
  private final LinearLayout content;
  private String selectedId = "";

  TripPanel(Context context, boolean map, Runnable reload) {
    super(context);
    this.map = map;
    setOrientation(VERTICAL);
    setPadding(0, dp(6), 0, dp(12));

    LinearLayout header = new LinearLayout(context);
    header.setGravity(Gravity.CENTER_VERTICAL);
    header.addView(label(map ? "주행 지도" : "주행 기록", 25, TEXT, true),
        new LayoutParams(0, LayoutParams.WRAP_CONTENT, 1));
    refresh = button("새로고침");
    refresh.setContentDescription("주행 기록 새로고침");
    refresh.setOnClickListener(view -> reload.run());
    header.addView(refresh);
    addView(header);

    status = label("", 14, AMBER, false);
    status.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
    addSpaced(this, status, 8);
    content = new LinearLayout(context);
    content.setOrientation(VERTICAL);
    addSpaced(this, content, 12);
    bind(null, false, null);
  }

  void bind(JSONObject data, boolean loading, String notice) {
    refresh.setEnabled(!loading);
    refresh.setAlpha(loading ? 0.6f : 1f);
    String message = loading ? "주행 기록을 불러오는 중…" : "";
    if (notice != null && !notice.trim().isEmpty()) {
      message = message.isEmpty() ? notice : message + "\n" + notice;
    }
    if (data != null && data.optBoolean("partial")) {
      message += (message.isEmpty() ? "" : "\n") + "일부 주행 기록 또는 GPS 구간이 누락되었습니다.";
    }
    status.setText(message);
    status.setVisibility(message.isEmpty() ? GONE : VISIBLE);
    List<JSONObject> trips = new ArrayList<>();
    JSONArray items = data == null ? null : data.optJSONArray("trips");
    if (items != null) {
      for (int i = 0; i < items.length(); i++) {
        JSONObject trip = items.optJSONObject(i);
        if (trip != null) trips.add(trip);
      }
    }
    showTrips(trips, loading);
  }

  private void showTrips(List<JSONObject> trips, boolean loading) {
    content.removeAllViews();
    if (trips.isEmpty()) {
      if (!loading) {
        LinearLayout empty = card();
        empty.addView(label("표시할 주행 기록이 없습니다.", 17, TEXT, true));
        addSpaced(content, empty, 0);
      }
      return;
    }
    if (!map) {
      for (JSONObject trip : trips) addSpaced(content, tripCard(trip), 10);
      addSpaced(content, label("경고와 긴급은 주행 보조 알림 횟수입니다. 오류는 기록된 오류 메시지 수이며 고장 건수와 다를 수 있습니다.", 13, MUTED, false), 12);
      return;
    }

    JSONObject selected = trips.get(0);
    for (JSONObject trip : trips) {
      if (trip.optString("id").equals(selectedId)) {
        selected = trip;
        break;
      }
    }
    selectedId = selected.optString("id");
    Button picker = button(tripName(selected, trips.indexOf(selected)) + "  ▾");
    picker.setGravity(Gravity.CENTER_VERTICAL | Gravity.START);
    picker.setContentDescription("표시할 주행 선택, " + tripName(selected, trips.indexOf(selected)));
    picker.setOnClickListener(view -> {
      PopupMenu menu = new PopupMenu(getContext(), picker);
      for (int i = 0; i < trips.size(); i++) {
        menu.getMenu().add(0, i, i, tripName(trips.get(i), i));
      }
      menu.setOnMenuItemClickListener(item -> {
        selectedId = trips.get(item.getItemId()).optString("id");
        showTrips(trips, loading);
        return true;
      });
      menu.show();
    });
    addSpaced(content, picker, 0);
    LinearLayout panel = card();
    List<Geo> points = readPath(selected.optJSONArray("path"));
    Geo first = null, last = null;
    for (Geo point : points) {
      if (point != null) {
        if (first == null) first = point;
        last = point;
      }
    }
    if (last == null) {
      panel.addView(label("이 주행에는 표시할 GPS 좌표가 없습니다.", 16, TEXT, true));
    } else {
      RouteView route = new RouteView(getContext(), points, first, last);
      panel.addView(route, new LayoutParams(LayoutParams.MATCH_PARENT, dp(238)));
      TextView legend = label(first == last ? "● 마지막 GPS (수신 지점 1개)"
          : "● 시작 GPS    ◎ 마지막 GPS", 13, MINT, true);
      addSpaced(panel, legend, 8);
      addSpaced(panel, label(String.format(Locale.ROOT, "선택한 주행의 마지막 수신 좌표  %.5f, %.5f",
          last.latitude, last.longitude), 13, TEXT, false), 4);
      addSpaced(panel, label("마지막 GPS 지점은 실제 주차 위치와 다를 수 있습니다.", 12, MUTED, false), 4);
      final Geo fix = last;
      Button openMap = button("마지막 지점을 지도 앱에서 보기");
      openMap.setOnClickListener(v -> confirmMap(fix));
      addSpaced(panel, openMap, 10);
    }
    addSpaced(content, panel, 12);
    addSpaced(content, tripCard(selected), 12);
  }

  private void confirmMap(Geo fix) {
    new android.app.AlertDialog.Builder(getContext()).setTitle("지도 앱으로 열기")
        .setMessage("선택한 주행의 마지막 GPS 좌표 한 곳을 외부 지도 앱에 전달합니다.")
        .setNegativeButton("취소", null)
        .setPositiveButton("지도 열기", (dialog, which) -> {
          String point = String.format(Locale.ROOT, "%.6f,%.6f", fix.latitude, fix.longitude);
          try {
            getContext().startActivity(new android.content.Intent(android.content.Intent.ACTION_VIEW,
                android.net.Uri.parse("geo:" + point + "?q=" + point)));
          } catch (android.content.ActivityNotFoundException | SecurityException e) {
            android.widget.Toast.makeText(getContext(), "사용 가능한 지도 앱이 없습니다.", android.widget.Toast.LENGTH_SHORT).show();
          }
        }).show();
  }

  private String tripName(JSONObject trip, int index) {
    String date = tripTime(trip);
    return index == 0 ? "최근 주행 · " + date : (index + 1) + "번째 주행 · " + date;
  }

  private String tripTime(JSONObject trip) {
    long time = trip.optLong("time", 0);
    return time > 0 ? new SimpleDateFormat("yyyy.MM.dd HH:mm", Locale.KOREA).format(new Date(time)) : "시간 미확인";
  }

  private LinearLayout tripCard(JSONObject trip) {
    LinearLayout card = card();
    card.addView(label(tripTime(trip), 17, TEXT, true));
    LinearLayout stats = new LinearLayout(getContext());
    metric(stats, "거리", number(trip, "distanceM", 0.001, "%.1f km"));
    metric(stats, "시간", duration(trip));
    metric(stats, "평균 속도", number(trip, "avgKph", 1, "%.1f km/h"));
    addSpaced(card, stats, 12);
    LinearLayout alerts = new LinearLayout(getContext());
    count(alerts, trip, "warnings", "경고", AMBER);
    count(alerts, trip, "critical", "긴급", RED);
    count(alerts, trip, "errors", "오류", RED);
    addSpaced(card, alerts, 9);
    if (trip.optBoolean("partial")) {
      addSpaced(card, label("일부 구간 또는 통계 누락", 12, AMBER, false), 5);
    }
    return card;
  }

  private static String number(JSONObject trip, String key, double scale, String format) {
    double value = trip.optDouble(key, Double.NaN);
    return Double.isFinite(value) && value >= 0 ? String.format(Locale.KOREA, format, value * scale) : "—";
  }

  private static String duration(JSONObject trip) {
    double raw = trip.optDouble("durationS", Double.NaN);
    if (!Double.isFinite(raw) || raw < 0) return "—";
    long seconds = (long) raw;
    if (seconds < 60) return seconds + "초";
    long minutes = seconds / 60;
    return minutes < 60 ? minutes + "분" : (minutes / 60) + "시간 " + (minutes % 60) + "분";
  }

  private void metric(LinearLayout row, String title, String value) {
    LinearLayout cell = new LinearLayout(getContext());
    cell.setOrientation(VERTICAL);
    cell.setPadding(0, 0, dp(6), 0);
    cell.addView(label(title, 12, MUTED, false));
    addSpaced(cell, label(value, 15, TEXT, true), 2);
    row.addView(cell, new LayoutParams(0, LayoutParams.WRAP_CONTENT, 1));
  }

  private void count(LinearLayout row, JSONObject trip, String key, String title, int color) {
    String value = number(trip, key, 1, "%.0f건");
    int textColor = trip.optDouble(key, 0) > 0 ? color : MUTED;
    row.addView(label(title + " " + value, 13, textColor, true),
        new LayoutParams(0, LayoutParams.WRAP_CONTENT, 1));
  }

  private int dp(int value) {
    return Math.round(value * getResources().getDisplayMetrics().density);
  }

  private void addSpaced(LinearLayout parent, View child, int top) {
    LayoutParams params = new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT);
    params.topMargin = dp(top);
    parent.addView(child, params);
  }

  private TextView label(String text, int size, int color, boolean bold) {
    TextView view = new TextView(getContext());
    view.setText(text);
    view.setTextSize(size);
    view.setTextColor(color);
    if (bold) view.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
    return view;
  }

  private LinearLayout card() {
    LinearLayout view = new LinearLayout(getContext());
    view.setOrientation(VERTICAL);
    view.setBackground(round(CARD, 16));
    view.setPadding(dp(14), dp(13), dp(14), dp(13));
    return view;
  }

  private Button button(String text) {
    Button view = new Button(getContext());
    view.setText(text);
    view.setTextColor(MINT);
    view.setTextSize(14);
    view.setAllCaps(false);
    view.setMinHeight(dp(48));
    view.setPadding(dp(14), dp(8), dp(14), dp(8));
    view.setBackground(round(CONTROL, 13));
    return view;
  }

  private GradientDrawable round(int color, int radius) {
    GradientDrawable background = new GradientDrawable();
    background.setColor(color);
    background.setCornerRadius(dp(radius));
    return background;
  }

  private static final class Geo {
    final double latitude, longitude, longitudeUnwrapped;

    Geo(double latitude, double longitude, double longitudeUnwrapped) {
      this.latitude = latitude;
      this.longitude = longitude;
      this.longitudeUnwrapped = longitudeUnwrapped;
    }
  }

  private static List<Geo> readPath(JSONArray path) {
    List<Geo> points = new ArrayList<>();
    if (path == null) return points;
    double previousLongitude = Double.NaN;
    for (int i = 0; i < path.length(); i++) {
      JSONArray pair = path.optJSONArray(i);
      double latitude = pair == null ? Double.NaN : pair.optDouble(0);
      double longitude = pair == null ? Double.NaN : pair.optDouble(1);
      if (!Double.isFinite(latitude) || !Double.isFinite(longitude) ||
          Math.abs(latitude) > 90 || Math.abs(longitude) > 180) {
        points.add(null);
        continue;
      }
      double unwrapped = longitude;
      if (Double.isFinite(previousLongitude)) {
        unwrapped = previousLongitude + Math.IEEEremainder(longitude - previousLongitude, 360);
      }
      points.add(new Geo(latitude, longitude, unwrapped));
      previousLongitude = unwrapped;
    }
    return points;
  }

  private final class RouteView extends View {
    private final List<Geo> points;
    private final Geo first, last;
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Path path = new Path();
    private final double lonScale, midX, midY, width, height;

    RouteView(Context context, List<Geo> points, Geo first, Geo last) {
      super(context);
      this.points = points;
      this.first = first;
      this.last = last;
      setBackground(round(Color.rgb(11, 22, 26), 12));
      setClipToOutline(true);
      setContentDescription("선택한 주행의 GPS 경로, 시작 지점과 마지막 수신 지점 표시");
      double minLat = first.latitude, maxLat = first.latitude;
      double minLon = first.longitudeUnwrapped, maxLon = first.longitudeUnwrapped;
      for (Geo point : points) {
        if (point == null) continue;
        minLat = Math.min(minLat, point.latitude);
        maxLat = Math.max(maxLat, point.latitude);
        minLon = Math.min(minLon, point.longitudeUnwrapped);
        maxLon = Math.max(maxLon, point.longitudeUnwrapped);
      }
      midY = (minLat + maxLat) / 2;
      lonScale = Math.max(1e-9, Math.cos(Math.toRadians(midY)));
      midX = (minLon + maxLon) / 2;
      width = Math.max(0.00006, (maxLon - minLon) * lonScale);
      height = Math.max(0.00006, maxLat - minLat);
    }

    @Override protected void onDraw(Canvas canvas) {
      super.onDraw(canvas);
      paint.setColor(Color.rgb(25, 43, 47));
      paint.setStrokeWidth(dp(1));
      for (int x = dp(18); x < getWidth(); x += dp(28)) canvas.drawLine(x, 0, x, getHeight(), paint);
      for (int y = dp(18); y < getHeight(); y += dp(28)) canvas.drawLine(0, y, getWidth(), y, paint);
      double scale = Math.max(0, Math.min((getWidth() - dp(38)) / width, (getHeight() - dp(38)) / height));
      path.reset();
      boolean segment = false;
      paint.setColor(MINT);
      for (Geo point : points) {
        if (point == null) {
          segment = false;
          continue;
        }
        float x = x(point, scale), y = y(point, scale);
        if (segment) path.lineTo(x, y);
        else {
          path.moveTo(x, y);
          canvas.drawCircle(x, y, dp(2), paint);
        }
        segment = true;
      }

      paint.setStyle(Paint.Style.STROKE);
      paint.setStrokeWidth(dp(3));
      paint.setStrokeCap(Paint.Cap.ROUND);
      paint.setStrokeJoin(Paint.Join.ROUND);
      canvas.drawPath(path, paint);
      paint.setStyle(Paint.Style.FILL);
      paint.setColor(BLUE);
      canvas.drawCircle(x(first, scale), y(first, scale), dp(5), paint);
      paint.setColor(MINT);
      canvas.drawCircle(x(last, scale), y(last, scale), dp(7), paint);
      paint.setColor(Color.rgb(11, 22, 26));
      canvas.drawCircle(x(last, scale), y(last, scale), dp(4), paint);
      paint.setColor(MINT);
      canvas.drawCircle(x(last, scale), y(last, scale), dp(2), paint);
    }

    private float x(Geo point, double scale) {
      return (float) (getWidth() / 2.0 + (point.longitudeUnwrapped - midX) * lonScale * scale);
    }

    private float y(Geo point, double scale) {
      return (float) (getHeight() / 2.0 - (point.latitude - midY) * scale);
    }
  }
}
