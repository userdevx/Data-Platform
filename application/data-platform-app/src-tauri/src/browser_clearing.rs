//! Clears the cookies and cache kept by the app's own web view. Everyone who
//! uses DataWorc on this computer shares them, so any logged-in user may.

use crate::messaging_bridge::with_data_management_account;
use tauri::WebviewWindow;

const FAILED: &str = "Couldn't clear cookies or cache. Try again.";

/// Clears all of it. The web view can't clear a time range: asked for one, it
/// reports success and leaves cookies and some of the cache behind.
#[tauri::command]
pub async fn clear_browser_data(
    window: WebviewWindow,
    cookies: bool,
    cache: bool,
) -> Result<(), String> {
    if !cookies && !cache {
        return Err(FAILED.to_string());
    }
    tauri::async_runtime::spawn_blocking(move || {
        with_data_management_account(|_| Ok(()))?;
        web_view::clear(&window, cookies, cache)
    })
    .await
    .map_err(|_| FAILED.to_string())?
}

#[cfg(target_os = "linux")]
mod web_view {
    use super::FAILED;
    use std::sync::mpsc;
    use std::time::Duration;
    use tauri::WebviewWindow;
    use webkit2gtk::{
        gio, glib, WebViewExt, WebsiteDataManager, WebsiteDataManagerExt,
        WebsiteDataManagerExtManual, WebsiteDataTypes,
    };

    const WAIT: Duration = Duration::from_secs(30);

    fn types(cookies: bool, cache: bool) -> WebsiteDataTypes {
        let mut types = WebsiteDataTypes::empty();
        if cookies {
            types |= WebsiteDataTypes::COOKIES;
        }
        if cache {
            types |= WebsiteDataTypes::MEMORY_CACHE
                | WebsiteDataTypes::DISK_CACHE
                | WebsiteDataTypes::DOM_CACHE;
        }
        types
    }

    /// Runs `start` on the window's own thread and waits for its answer.
    fn ask<T: Send + 'static>(
        window: &WebviewWindow,
        start: impl FnOnce(WebsiteDataManager, mpsc::Sender<Result<T, glib::Error>>) + Send + 'static,
    ) -> Result<T, String> {
        let (sender, answer) = mpsc::channel();
        window
            .with_webview(move |view| {
                if let Some(manager) = view.inner().website_data_manager() {
                    start(manager, sender);
                }
            })
            .map_err(|_| FAILED.to_string())?;
        answer
            .recv_timeout(WAIT)
            .map_err(|_| FAILED.to_string())?
            .map_err(|_| FAILED.to_string())
    }

    pub fn clear(window: &WebviewWindow, cookies: bool, cache: bool) -> Result<(), String> {
        ask(window, move |manager, sender| {
            manager.clear(
                types(cookies, cache),
                glib::TimeSpan::from_seconds(0),
                gio::Cancellable::NONE,
                move |result| {
                    let _ = sender.send(result);
                },
            );
        })?;
        // The cache refills as the app draws its own pages, so only cookies
        // can be proven gone.
        if cookies && cookie_sites(window)? > 0 {
            return Err(FAILED.to_string());
        }
        Ok(())
    }

    fn cookie_sites(window: &WebviewWindow) -> Result<usize, String> {
        ask(window, |manager, sender| {
            manager.fetch(
                WebsiteDataTypes::COOKIES,
                gio::Cancellable::NONE,
                move |result| {
                    let _ = sender.send(result.map(|sites| sites.len()));
                },
            );
        })
    }
}

#[cfg(not(target_os = "linux"))]
mod web_view {
    use tauri::WebviewWindow;

    pub fn clear(_: &WebviewWindow, _: bool, _: bool) -> Result<(), String> {
        Err("Clearing cookies and cache isn't available on this system.".to_string())
    }
}
