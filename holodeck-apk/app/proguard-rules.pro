# JavaScript calls these methods by name, outside Java's reference graph.
-keepattributes RuntimeVisibleAnnotations
-keepclassmembers class pl.lastlook.holodeck.HolodeckPrefs {
    @android.webkit.JavascriptInterface public <methods>;
}
