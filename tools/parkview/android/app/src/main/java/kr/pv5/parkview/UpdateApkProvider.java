package kr.pv5.parkview;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.database.MatrixCursor;
import android.net.Uri;
import android.os.ParcelFileDescriptor;
import android.provider.OpenableColumns;

import java.io.File;
import java.io.FileNotFoundException;

/** Grants the Android installer read access to one staged APK in the app's private cache. */
public final class UpdateApkProvider extends ContentProvider {
  static final String MIME = "application/vnd.android.package-archive";

  static File directory(Context context) {
    return new File(context.getCacheDir(), "app-update");
  }

  static File file(Context context, String name) {
    return name != null && name.matches("parkview-[0-9]+\\.apk") ? new File(directory(context), name) : null;
  }

  static Uri uri(Context context, File apk) {
    return new Uri.Builder().scheme("content").authority(context.getPackageName() + ".update")
        .appendPath(apk.getName()).build();
  }

  private File file(Uri uri) {
    if (!"content".equals(uri.getScheme()) || !(getContext().getPackageName() + ".update").equals(uri.getAuthority()) ||
        uri.getPathSegments().size() != 1 || uri.getQuery() != null || uri.getFragment() != null) return null;
    return file(getContext(), uri.getLastPathSegment());
  }

  @Override public boolean onCreate() { return true; }
  @Override public String getType(Uri uri) { return file(uri) == null ? null : MIME; }

  @Override public ParcelFileDescriptor openFile(Uri uri, String mode) throws FileNotFoundException {
    File apk = file(uri);
    if (!"r".equals(mode) || apk == null || !apk.isFile()) throw new FileNotFoundException();
    return ParcelFileDescriptor.open(apk, ParcelFileDescriptor.MODE_READ_ONLY);
  }

  @Override public Cursor query(Uri uri, String[] projection, String selection, String[] args, String order) {
    File apk = file(uri);
    if (apk == null || !apk.isFile()) return null;
    String[] columns = projection == null ? new String[] {OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE} : projection;
    MatrixCursor cursor = new MatrixCursor(columns, 1);
    MatrixCursor.RowBuilder row = cursor.newRow();
    for (String column : columns)
      row.add(OpenableColumns.DISPLAY_NAME.equals(column) ? "parkview-update.apk" :
          OpenableColumns.SIZE.equals(column) ? apk.length() : null);
    return cursor;
  }

  @Override public Uri insert(Uri uri, ContentValues values) { throw new UnsupportedOperationException(); }
  @Override public int update(Uri uri, ContentValues values, String where, String[] args) { throw new UnsupportedOperationException(); }
  @Override public int delete(Uri uri, String where, String[] args) { throw new UnsupportedOperationException(); }
}
