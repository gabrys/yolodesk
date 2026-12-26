# JavaScript calls these methods by name, outside Java's reference graph.
-keepattributes RuntimeVisibleAnnotations
-keepclassmembers class pl.lastlook.yolodesk.YolodeskPrefs {
    @android.webkit.JavascriptInterface public <methods>;
}
