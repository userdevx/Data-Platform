//! Previews and clears the logged-in user's data. Requests carry the active
//! login, never an account, so the engine confirms for itself who is asking.

use crate::messaging_bridge::with_data_management_login;
use crate::native_account_bridge::run_account_module;
use serde::Deserialize;
use serde_json::{json, Value};

const DATA_CLEARING: &str = "engine.accounts.native_data_clearing";
const GENERIC: &str = "Couldn't read or clear your data. Try again.";

fn engine_value(response: Value) -> Result<Value, String> {
    if response["ok"].as_bool() == Some(true) {
        return Ok(response["value"].clone());
    }
    Err(response["message"].as_str().unwrap_or(GENERIC).to_string())
}

/// The login is held for the whole request, so it can't change part way through.
async fn for_active_user(
    request: impl FnOnce(&str) -> Value + Send + 'static,
) -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(move || {
        with_data_management_login(|access_token| {
            run_account_module(DATA_CLEARING, &request(access_token)).map_err(|_| GENERIC.to_string())
        })
        .and_then(engine_value)
    })
    .await
    .map_err(|_| GENERIC.to_string())?
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClearSelectedDataRequest {
    account_id: String,
    items: Value,
}

#[tauri::command]
pub async fn preview_selected_data(
    range: String,
    categories: Vec<String>,
) -> Result<Value, String> {

    for_active_user(move |access_token| {
        json!({
            "operation": "preview_selection",
            "access_token": access_token,
            "range": range,
            "categories": categories,
        })
    })
    .await
}

#[tauri::command]
pub async fn clear_selected_data(
    request: ClearSelectedDataRequest,
) -> Result<Value, String> {

    for_active_user(move |access_token| {
        json!({
            "operation": "clear_selection",
            "access_token": access_token,
            "account_id": request.account_id,
            "items": request.items,
        })
    })
    .await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn selected_categories_require_an_active_login() {

        let preview = tauri::async_runtime::block_on(
            preview_selected_data(
                "all".to_string(),
                vec![
                    "History".to_string(),
                    "Saved Memories".to_string(),
                    "Connected Files".to_string(),
                ],
            ),
        );

        let clear = tauri::async_runtime::block_on(
            clear_selected_data(
                ClearSelectedDataRequest {
                    account_id: "unverified".to_string(),
                    items: json!({
                        "Connected Files": {
                            "since": null,
                            "until": "2026-12-29T00:00:00+00:00",
                            "expected": 1,
                            "token": "a".repeat(64)
                        }
                    }),
                },
            ),
        );

        assert_eq!(
            preview,
            Err("Login required".to_string())
        );

        assert_eq!(
            clear,
            Err("Login required".to_string())
        );
    }


    #[test]
    fn engine_values_and_messages_reach_the_user() {
        assert_eq!(
            engine_value(json!({"ok": true, "value": {"removed": 2}})),
            Ok(json!({"removed": 2}))
        );
        assert_eq!(
            engine_value(json!({"ok": false, "message": "This account can't clear data."})),
            Err("This account can't clear data.".to_string())
        );
        assert_eq!(engine_value(json!({})), Err(GENERIC.to_string()));
    }

    #[test]
    fn real_clearing_engine_answers_and_refuses_a_malformed_request() {
        let response = run_account_module(DATA_CLEARING, &json!({})).expect("engine response");
        assert_eq!(response["code"], "invalid_request");
    }
}
