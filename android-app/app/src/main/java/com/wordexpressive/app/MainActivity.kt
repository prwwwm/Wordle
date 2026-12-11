```kotlin
package com.wordexpressive.app

import android.annotation.SuppressLint
import android.graphics.Color
import android.os.Bundle
import android.view.ViewGroup
import android.webkit.JavascriptInterface
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.enableEdgeToEdge
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.webkit.WebViewAssetLoader
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors

class MainActivity : ComponentActivity() {

    private lateinit var rootContainer: FrameLayout
    private lateinit var webView: WebView
    private val networkExecutor = Executors.newCachedThreadPool()

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge()
        super.onCreate(savedInstanceState)

        rootContainer = FrameLayout(this).apply {
            setBackgroundColor(Color.parseColor("#FEF7FF"))
        }

        webView = WebView(this).apply {
            layoutParams = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        }

        rootContainer.addView(webView)
        setContentView(rootContainer)

        // Pad container for status bar, gesture bar, and soft keyboard (IME)
        ViewCompat.setOnApplyWindowInsetsListener(rootContainer) { view, windowInsets ->
            val bars = windowInsets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime()
            )
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            windowInsets
        }

        val assetLoader = WebViewAssetLoader.Builder()
            .addPathHandler("/assets/", WebViewAssetLoader.AssetsPathHandler(this))
            .build()

        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
            cacheMode = WebSettings.LOAD_DEFAULT
        }

        webView.webChromeClient = WebChromeClient()
        webView.webViewClient = object : WebViewClient() {
            override fun shouldInterceptRequest(
                view: WebView,
                request: WebResourceRequest
            ): WebResourceResponse? {
                return assetLoader.shouldInterceptRequest(request.url)
            }
        }

        webView.addJavascriptInterface(NativeBridge(), "AndroidBridge")
        webView.loadUrl("https://appassets.androidplatform.net/assets/index.html")

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                webView.evaluateJavascript("window.WordExpressiveApp?.handleBack?.()") { result ->
                    if (result != "\"handled\"") {
                        isEnabled = false
                        onBackPressedDispatcher.onBackPressed()
                    }
                }
            }
        })
    }

    inner class NativeBridge {
        @JavascriptInterface
        fun setSystemBarTheme(hexColor: String, isDark: Boolean) {
            runOnUiThread {
                try {
                    val color = Color.parseColor(hexColor)
                    rootContainer.setBackgroundColor(color)
                    val controller = WindowInsetsControllerCompat(window, webView)
                    controller.isAppearanceLightStatusBars = !isDark
                    controller.isAppearanceLightNavigationBars = !isDark
                } catch (_: Exception) {
                }
            }
        }

        @JavascriptInterface
        fun fetchNytWordle(dateStr: String, callbackId: String) {
            if (!Regex("^\\d{4}-\\d{2}-\\d{2}$").matches(dateStr)) {
                dispatchResult(callbackId, false, "Invalid date format")
                return
            }
            fetchUrl("https://www.nytimes.com/svc/wordle/v2/$dateStr.json", callbackId)
        }

        @JavascriptInterface
        fun fetchWordlist(callbackId: String) {
            fetchUrl("https://raw.githubusercontent.com/tabatkins/wordle-list/main/words", callbackId)
        }

        private fun fetchUrl(targetUrl: String, callbackId: String) {
            networkExecutor.execute {
                var conn: HttpURLConnection? = null
                try {
                    conn = (URL(targetUrl).openConnection() as HttpURLConnection).apply {
                        requestMethod = "GET"
                        connectTimeout = 6000
                        readTimeout = 6000
                        setRequestProperty("User-Agent", "Mozilla/5.0 (Linux; Android) WordExpressive/1.0")
                        setRequestProperty("Accept", "application/json, text/plain")
                    }
                    val code = conn.responseCode
                    if (code in 200..299) {
                        val text = conn.inputStream.bufferedReader().use { it.readText() }
                        dispatchResult(callbackId, true, text)
                    } else {
                        dispatchResult(callbackId, false, "HTTP $code")
                    }
                } catch (e: Exception) {
                    dispatchResult(callbackId, false, e.message ?: "Network error")
                } finally {
                    conn?.disconnect()
                }
            }
        }

        private fun dispatchResult(callbackId: String, ok: Boolean, payload: String) {
            val envelope = JSONObject().apply {
                put("ok", ok)
                if (ok) put("data", payload) else put("error", payload)
            }.toString()
            val quotedEnvelope = JSONObject.quote(envelope)
            val quotedId = JSONObject.quote(callbackId)
            runOnUiThread {
                webView.evaluateJavascript(
                    "window.__androidBridgeResolve($quotedId, $quotedEnvelope);",
                    null
                )
            }
        }
    }

    override fun onDestroy() {
        networkExecutor.shutdownNow()
        webView.destroy()
        super.onDestroy()
    }
}
```
