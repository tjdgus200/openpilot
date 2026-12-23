package kr.pv5.parkview;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.LinearGradient;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.Shader;
import android.graphics.Typeface;
import android.view.View;
import org.json.JSONArray;
import org.json.JSONObject;

public final class VehicleCard extends View {
  private static final int CARD = 0xff141d21, PANEL = 0xff10191d, LINE = 0xff304246;
  private static final int TEXT = 0xfff1f7f5, MUTED = 0xffa2b4b0, MINT = 0xff5bd5bd;
  private static final int OLD = 0xffffca86;
  private static final String[] WHEELS = {"앞 왼쪽", "앞 오른쪽", "뒤 왼쪽", "뒤 오른쪽"};
  private static final float WIDTH = 336, HEIGHT = 374;
  private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
  private final Path path = new Path();
  private final Shader body = new LinearGradient(118, 0, 222, 0,
      new int[]{0xff71878b, 0xffd6e2e2, 0xfff4f9f7, 0xffd9e4e2, 0xff73878b},
      new float[]{0, .14f, .44f, .76f, 1}, Shader.TileMode.CLAMP);
  private final Shader glass = new LinearGradient(0, 108, 0, 261,
      0xff385760, 0xff24343d, Shader.TileMode.CLAMP);
  private final Reading[] tires = new Reading[4];
  private Reading door, soc, temperature, power;
  private boolean disconnected;
  private String doorText = "";

  private static final class Reading {
    final String value;
    final boolean stale;

    Reading(String value, boolean stale) {
      this.value = value;
      this.stale = stale;
    }
  }

  public VehicleCard(Context context) {
    super(context);
    setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_YES);
    bind(null, false);
  }

  public void bind(JSONObject status, boolean disconnected) {
    this.disconnected = disconnected;
    JSONArray groups = status == null ? null : status.optJSONArray("groups");
    for (int i = 0; i < tires.length; i++) tires[i] = find(groups, "타이어 공기압", WHEELS[i]);
    door = find(groups, "차량", "운전석 문");
    doorText = door == null ? "운전석 문 · 수신 대기"
        : door.stale || disconnected ? "운전석 문 · 최근 " + door.value
        : "운전석 문 · " + door.value;
    soc = find(groups, "배터리·충전", "배터리 잔량");
    temperature = find(groups, "배터리·충전", "최고 배터리 온도");
    power = find(groups, "배터리·충전", "팩 전력");

    StringBuilder description = new StringBuilder("PV5 차량 상태, ").append(source()).append(", ").append(doorText);
    for (int i = 0; i < tires.length; i++) describe(description, WHEELS[i] + " 공기압", tires[i]);
    describe(description, "배터리 잔량", soc);
    describe(description, "최고 배터리 온도", temperature);
    describe(description, "팩 전력", power);
    setContentDescription(description);
    invalidate();
  }

  private static Reading find(JSONArray groups, String title, String name) {
    if (groups == null) return null;
    for (int i = 0; i < groups.length(); i++) {
      JSONObject group = groups.optJSONObject(i);
      if (group == null || !title.equals(group.optString("title"))) continue;
      JSONArray items = group.optJSONArray("items");
      if (items == null) continue;
      for (int j = 0; j < items.length(); j++) {
        JSONObject item = items.optJSONObject(j);
        if (item == null || item.isNull("value")) continue;
        String label = item.optString("label");
        if (label.equals(name) || label.startsWith(name + " (")) {
          String value = item.optString("value").trim();
          if (!value.isEmpty()) return new Reading(value, label.contains("최근 값"));
        }
      }
    }
    return null;
  }

  private void describe(StringBuilder description, String label, Reading reading) {
    description.append(", ").append(label).append(' ');
    if (reading == null) description.append("수신 대기");
    else {
      if (disconnected || reading.stale) description.append("최근 값 ");
      description.append(reading.value);
    }
  }

  private String source() {
    if (disconnected) return "이전 수신값";
    if (door != null || soc != null || temperature != null || power != null) return "차량 데이터";
    for (Reading tire : tires) if (tire != null) return "차량 데이터";
    return "차량 데이터 수신 대기";
  }

  @Override protected void onMeasure(int widthSpec, int heightSpec) {
    float density = getResources().getDisplayMetrics().density;
    int width = resolveSize(Math.round(WIDTH * density), widthSpec);
    float scale = Math.min(width / WIDTH, density * 1.28f);
    setMeasuredDimension(width, resolveSize(Math.round(HEIGHT * scale), heightSpec));
  }

  @Override protected void onDraw(Canvas canvas) {
    super.onDraw(canvas);
    float density = getResources().getDisplayMetrics().density;
    float scale = Math.min(getWidth() / WIDTH, density * 1.28f);
    box(canvas, 0, 0, getWidth(), getHeight(), 16 * density, CARD);
    canvas.save();
    canvas.translate((getWidth() - WIDTH * scale) / 2, 0);
    canvas.scale(scale, scale);
    text(canvas, "PV5", 16, 28, 21, TEXT, true, Paint.Align.LEFT, 75);
    text(canvas, source(), 320, 27, 12, disconnected ? OLD : MUTED, false, Paint.Align.RIGHT, 175);
    box(canvas, 12, 42, 324, 304, 13, PANEL);
    text(canvas, "타이어 공기압", 26, 65, 12, MUTED, true, Paint.Align.LEFT, 98);
    text(canvas, "전방 ↑", 168, 65, 11, MUTED, false, Paint.Align.CENTER, 72);
    drawVehicle(canvas);
    tire(canvas, 0, 64, 114, 118);
    tire(canvas, 1, 272, 114, 118);
    tire(canvas, 2, 64, 208, 223);
    tire(canvas, 3, 272, 208, 223);
    boolean open = door != null && !door.stale && !disconnected && "열림".equals(door.value);
    text(canvas, doorText, 168, 289, 12, open ? MINT : readingColor(door), open, Paint.Align.CENTER, 260);

    line(canvas, 16, 317, 320, 317, LINE, 1);
    line(canvas, 112, 329, 112, 358, LINE, 1);
    line(canvas, 224, 329, 224, 358, LINE, 1);
    metric(canvas, "배터리 잔량", soc, 58);
    metric(canvas, "최고 배터리 온도", temperature, 168);
    metric(canvas, "팩 전력", power, 278);
    canvas.restore();
  }

  private void tire(Canvas canvas, int index, float x, float y, float axle) {
    Reading reading = tires[index];
    boolean left = index % 2 == 0;
    float start = left ? 97 : 239;
    float end = left ? 118 : 218;
    line(canvas, start, axle, end, axle, LINE, 1);
    paint.setColor(readingColor(reading));
    canvas.drawCircle(end, axle, 2, paint);
    text(canvas, WHEELS[index], x, y - 14, 11, MUTED, false, Paint.Align.CENTER, 72);
    text(canvas, value(reading), x, y + 8, 15, readingColor(reading), true, Paint.Align.CENTER, 82);
    text(canvas, state(reading), x, y + 24, 10, readingColor(reading), false, Paint.Align.CENTER, 72);
  }

  private void metric(Canvas canvas, String label, Reading reading, float x) {
    text(canvas, label, x, 338, 11, MUTED, false, Paint.Align.CENTER, 101);
    text(canvas, value(reading), x, 358, 16, readingColor(reading), true, Paint.Align.CENTER, 100);
    if (reading != null && (disconnected || reading.stale))
      text(canvas, "최근 값", x, 369, 9, OLD, false, Paint.Align.CENTER, 100);
  }

  private String state(Reading reading) {
    if (reading == null) return "수신 대기";
    return disconnected || reading.stale ? "최근 값" : "";
  }

  private int readingColor(Reading reading) {
    if (reading == null) return MUTED;
    return disconnected || reading.stale ? OLD : TEXT;
  }

  private static String value(Reading reading) {
    return reading == null ? "—" : reading.value;
  }

  private void drawVehicle(Canvas c) {
    box(c, 110, 88, 226, 271, 27, 0xff0a1215);
    box(c, 115, 103, 130, 133, 4, 0xff202d34);
    box(c, 206, 103, 221, 133, 4, 0xff202d34);
    box(c, 115, 208, 130, 238, 4, 0xff202d34);
    box(c, 206, 208, 221, 238, 4, 0xff202d34);
    box(c, 116, 138, 129, 145, 3, 0xffa9baba);
    box(c, 207, 138, 220, 145, 3, 0xffa9baba);

    path.reset();
    path.moveTo(140, 79);
    path.quadTo(168, 75, 196, 79);
    path.quadTo(211, 81, 212, 101);
    path.lineTo(211, 245);
    path.quadTo(211, 262, 196, 266);
    path.lineTo(140, 266);
    path.quadTo(124, 263, 124, 246);
    path.lineTo(124, 103);
    path.quadTo(124, 84, 140, 79);
    path.close();
    paint.setShader(body);
    c.drawPath(path, paint);
    paint.setShader(null);

    box(c, 139, 84, 197, 96, 4, 0xffc5d5d5);
    box(c, 132, 86, 154, 89, 1, 0xfff7ffff);
    box(c, 182, 86, 204, 89, 1, 0xfff7ffff);
    line(c, 145, 94, 191, 94, 0xff859b9c, 1);
    polygon(c, glass, 0, 138, 101, 198, 101, 204, 121, 197, 134, 139, 134, 132, 121);
    line(c, 141, 105, 195, 105, 0xff75969f, 1);
    polygon(c, glass, 0, 129, 133, 136, 142, 136, 221, 129, 235);
    polygon(c, glass, 0, 207, 133, 200, 142, 200, 221, 207, 235);
    box(c, 139, 139, 197, 229, 7, 0xffedf4f1);
    box(c, 143, 143, 193, 225, 6, 0xffcbdad9);
    box(c, 146, 146, 190, 222, 5, 0xffdfe9e6);
    line(c, 150, 152, 150, 216, 0xffedf5f1, 1);
    line(c, 186, 152, 186, 216, 0xffedf5f1, 1);
    line(c, 129, 174, 136, 174, 0xff96aaaa, 2);
    line(c, 200, 174, 207, 174, 0xff96aaaa, 2);
    polygon(c, glass, 0, 140, 234, 196, 234, 201, 248, 193, 253, 143, 253, 135, 248);
    line(c, 145, 256, 191, 256, 0xff99adad, 1);
    box(c, 128, 245, 132, 256, 1, 0xff885762);
    box(c, 204, 245, 208, 256, 1, 0xff885762);
    box(c, 140, 260, 196, 263, 1, 0xff91a5a6);
    if (door != null && !door.stale && !disconnected && "열림".equals(door.value)) {
      polygon(c, null, 0xff327d70, 125, 137, 125, 171, 109, 167, 111, 150);
      line(c, 125, 137, 111, 150, MINT, 2);
      line(c, 111, 150, 109, 167, MINT, 2);
      line(c, 109, 167, 125, 171, MINT, 2);
    }
  }

  private void polygon(Canvas c, Shader shader, int color, float... points) {
    path.reset();
    path.moveTo(points[0], points[1]);
    for (int i = 2; i < points.length; i += 2) path.lineTo(points[i], points[i + 1]);
    path.close();
    paint.setColor(shader == null ? color : 0xffffffff);
    paint.setShader(shader);
    c.drawPath(path, paint);
    paint.setShader(null);
  }

  private void box(Canvas c, float l, float t, float r, float b, float radius, int color) {
    paint.setColor(color);
    c.drawRoundRect(l, t, r, b, radius, radius, paint);
  }

  private void line(Canvas c, float x1, float y1, float x2, float y2, int color, float width) {
    paint.setColor(color);
    paint.setStrokeWidth(width);
    c.drawLine(x1, y1, x2, y2, paint);
  }

  private void text(Canvas c, String value, float x, float y, float size, int color,
                    boolean bold, Paint.Align align, float maxWidth) {
    paint.setColor(color);
    paint.setTypeface(bold ? Typeface.DEFAULT_BOLD : Typeface.DEFAULT);
    paint.setTextAlign(align);
    paint.setTextSize(size);
    float width = paint.measureText(value);
    if (width > maxWidth) paint.setTextSize(size * maxWidth / width);
    c.drawText(value, x, y, paint);
  }
}
