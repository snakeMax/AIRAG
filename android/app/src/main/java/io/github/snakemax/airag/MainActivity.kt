package io.github.snakemax.airag

import android.annotation.SuppressLint
import android.content.Intent
import android.graphics.Color
import android.net.Uri
import android.os.Bundle
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.webkit.RenderProcessGoneDetail
import android.webkit.ValueCallback
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import com.chaquo.python.Python
import java.io.File
import kotlin.concurrent.thread

/**
 * Starts the Python server (the same code as the desktop app) and shows its web UI.
 * Links to other sites open in the phone's browser.
 */
class MainActivity : AppCompatActivity() {
    private lateinit var root: FrameLayout
    private lateinit var web: WebView
    private lateinit var splash: View
    private lateinit var splashText: TextView
    private var port = 0

    val folderPicker = registerForActivityResult(ActivityResultContracts.OpenDocumentTree()) { uri ->
        Bridge.onFolderPicked(this, uri)
    }
    val filesPicker = registerForActivityResult(ActivityResultContracts.OpenMultipleDocuments()) { uris ->
        Bridge.onFilesPicked(uris)
    }
    val micPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        speech?.onPermission(granted)
    }
    // <input type="file"> in the web UI (e.g. Analyze image on Home): WebView needs the app to open the picker
    private var fileCallback: ValueCallback<Array<Uri>>? = null
    private val filePicker = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { res ->
        val uris = WebChromeClient.FileChooserParams.parseResult(res.resultCode, res.data)
        fileCallback?.onReceiveValue(uris)
        fileCallback = null
    }
    private var speech: Speech? = null
    private var audioBridge: AudioBridge? = null
    private var share: ShareBridge? = null
    val notifyPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (granted) JobService.refresh(this)   // the search already running gets its notification now
    }
    var isInForeground = false
        private set
    private var pendingHash = ""

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        Bridge.attach(this)
        buildViews()
        clearCacheAfterUpdate()
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (::web.isInitialized && web.canGoBack()) web.goBack()
                else { isEnabled = false; onBackPressedDispatcher.onBackPressed() }
            }
        })
        pendingHash = intent?.getStringExtra(JobService.EXTRA_HASH) ?: ""
        share?.handle(intent)          // opened by sharing a picture to AIRAG
        startServer()
    }

    /** Tapping a "done" notification while the app is open: go to that result. */
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        share?.handle(intent)
        val hash = intent.getStringExtra(JobService.EXTRA_HASH) ?: return
        if (port != 0) web.loadUrl(pageUrl(port, hash)) else pendingHash = hash
    }

    private fun color(id: Int) = ContextCompat.getColor(this, id)

    @SuppressLint("SetJavaScriptEnabled")
    private fun buildViews() {
        root = FrameLayout(this).apply { setBackgroundColor(color(R.color.bg)) }
        web = WebView(this).apply {
            setBackgroundColor(color(R.color.bg))
            visibility = View.INVISIBLE
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.mediaPlaybackRequiresUserGesture = false   // sound effects when a search finishes
            settings.allowFileAccess = false                     // AIRAG's page is served over http; no file:// or content://
            settings.allowContentAccess = false
            settings.setGeolocationEnabled(false)
            settings.setSupportMultipleWindows(false)
            settings.useWideViewPort = true          // honour the page's viewport tag (no zoomed-out desktop layout)
            settings.loadWithOverviewMode = false
            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                    val url = request.url
                    if (url.host == "127.0.0.1" && url.port == port) return false
                    // only links the reader taps in AIRAG's own page open in the browser; frames inside the
                    // page (e.g. an interactive explainer) never open anything
                    if (request.isForMainFrame) openExternal(url)
                    return true
                }
                override fun onPageFinished(view: WebView, url: String) {
                    view.visibility = View.VISIBLE
                    splash.visibility = View.GONE
                    if (!keyAtStart && Uri.parse(url).host == "127.0.0.1") {
                        // older WebViews: hand the key to the main page only (this never runs in inner frames)
                        view.evaluateJavascript("window.__airagKey='${NativeKey.value}';" +
                            "window.dispatchEvent(new Event('airag-share'));", null)
                    }
                }
                override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
                    // the page's process crashed (e.g. a runaway explainer used all memory): start the screen
                    // again instead of closing the app; the server and running searches keep going
                    (view.parent as? ViewGroup)?.removeView(view)
                    view.destroy()
                    recreate()
                    return true
                }
            }
            webChromeClient = object : WebChromeClient() {
                override fun onShowFileChooser(view: WebView, callback: ValueCallback<Array<Uri>>,
                                               params: FileChooserParams): Boolean {
                    fileCallback?.onReceiveValue(null)
                    fileCallback = callback
                    return try {
                        filePicker.launch(params.createIntent())
                        true
                    } catch (e: Exception) {
                        fileCallback = null
                        false
                    }
                }
            }
        }
        speech = Speech(this, web).also { web.addJavascriptInterface(it, "AIRAGNative") }
        audioBridge = AudioBridge(this, web).also { web.addJavascriptInterface(it, "AIRAGAudio") }
        share = ShareBridge(this, web).also { web.addJavascriptInterface(it, "AIRAGShare") }
        web.addJavascriptInterface(DeviceBridge(applicationContext), "AIRAGDevice")   // read-only battery status
        val bar = ProgressBar(this).apply { isIndeterminate = true }
        splashText = TextView(this).apply {
            text = getString(R.string.starting)
            setTextColor(color(R.color.fg))
            textSize = 15f
            gravity = Gravity.CENTER
            setPadding(48, 32, 48, 0)
        }
        splash = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            addView(bar)
            addView(splashText)
        }
        val match = ViewGroup.LayoutParams.MATCH_PARENT
        root.addView(web, FrameLayout.LayoutParams(match, match))
        root.addView(splash, FrameLayout.LayoutParams(match, match))
        setContentView(root)
        // keep the page clear of the status bar, navigation bar and keyboard
        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime())
            v.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }
    }

    /** After installing a new version, drop the WebView's cached copies of the old version's pages. */
    private fun clearCacheAfterUpdate() {
        val prefs = getSharedPreferences("airag", MODE_PRIVATE)
        val stamp = packageManager.getPackageInfo(packageName, 0).lastUpdateTime.toString()  // changes with every install
        if (prefs.getString("cache_stamp", null) != stamp) {
            web.clearCache(true)
            prefs.edit().putString("cache_stamp", stamp).apply()
        }
    }

    fun clearWebCache() = runOnUiThread { web.clearCache(true) }

    private fun startServer() {
        val dataDir = File(filesDir, "airag").absolutePath
        thread(name = "airag-start") {
            try {
                val zone = java.util.TimeZone.getDefault().id
                val bridge = Python.getInstance().getModule("airag.android_bridge")
                val p = bridge.callAttr("start", dataDir, zone).toInt()
                pageKey = bridge.callAttr("ui_key").toString()
                runOnUiThread {
                    port = p
                    giveKey(p)
                    web.loadUrl(pageUrl(p, pendingHash))
                    pendingHash = ""
                }
            } catch (e: Throwable) {
                runOnUiThread { splashText.text = getString(R.string.start_failed, e.message ?: e.toString()) }
            }
        }
    }

    private var keyAtStart = false
    private var pageKey = ""

    /** AIRAG's page with this run's page key: only this app knows it, so other apps that find the local port
     *  can't start a session (the server drops the key from the address right away). */
    private fun pageUrl(p: Int, hash: String) = "http://127.0.0.1:$p/?k=" + Uri.encode(pageKey) + hash

    /** The native key goes only to pages from AIRAG's own address (never the sandboxed explainer frame). */
    private fun giveKey(p: Int) {
        if (keyAtStart || !WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) return
        try {
            WebViewCompat.addDocumentStartJavaScript(web, "window.__airagKey='${NativeKey.value}';", setOf("http://127.0.0.1:$p"))
            keyAtStart = true
        } catch (_: Exception) { }
    }

    override fun onPause() {
        isInForeground = false
        super.onPause()
    }

    override fun onResume() {
        super.onResume()
        isInForeground = true
        Bridge.onResume(this)
    }

    fun openExternal(uri: Uri) {
        if (!NetGuard.externalOk(uri)) return          // no intent:, file:, app or settings links from page content
        try {
            startActivity(Intent(Intent.ACTION_VIEW, uri).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        } catch (_: Exception) { }
    }

    override fun onDestroy() {
        Bridge.detach(this)
        speech?.destroy()
        audioBridge?.destroy()
        if (::web.isInitialized) web.destroy()
        super.onDestroy()
    }
}
