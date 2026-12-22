// SPDX-License-Identifier: AGPL-3.0-only

use std::{
    collections::{HashMap, HashSet},
    fs::File,
    io::Read,
    os::unix::fs::MetadataExt,
    sync::{LazyLock, Mutex},
    time::{Duration, Instant},
};

use axum::{
    Json, Router,
    extract::{DefaultBodyLimit, Extension},
    http::{
        HeaderValue, Method, StatusCode,
        header::{CACHE_CONTROL, LOCATION, REFERRER_POLICY},
    },
    response::{IntoResponse, Response},
    routing::{get, post},
};
use futures::future::BoxFuture;
use openidconnect::{
    AuthType, AuthUrl, AuthorizationCode, ClientId, ClientSecret, CsrfToken, EndpointMaybeSet,
    EndpointNotSet, EndpointSet, HttpRequest, HttpResponse, IssuerUrl, Nonce, PkceCodeChallenge,
    PkceCodeVerifier, RedirectUrl, Scope, TokenResponse, TokenUrl,
    core::{
        CoreAuthenticationFlow, CoreClient, CoreJwsSigningAlgorithm, CoreProviderMetadata,
        CoreTokenResponse,
    },
};
use reqwest::Url;
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::sync::Semaphore;
use tower_cookies::{Cookie, Cookies, cookie::SameSite};
use windmill_common::{
    auth::hash_token,
    db::DB,
    global_settings::{OAUTH_SETTING, REQUIRE_PREEXISTING_USER_FOR_OAUTH_SETTING},
    users::{EMAIL_COLUMN_MAX_LEN, VALID_EMAIL},
    utils::IS_SECURE,
};

const COOKIE: &str = "__Host-terrace-windmill-oidc";
const CALLBACK: &str = "/user/login_callback/keycloak";
const KEYCLOAK_PATH: &str = "/protocol/openid-connect/";
const ISSUER_ENV: &str = "TERRACE_WINDMILL_KEYCLOAK_ISSUER";
const LIFETIME: Duration = Duration::from_secs(300);
const MAX_ATTEMPTS: usize = 256;
const MAX_RESPONSE: usize = 256 * 1024;
const MAX_SUBJECTS_FILE: usize = 16 * 1024;
const RECOVERY_EMAIL: &str = "admin@windmill.dev";
const CLIENT_ID: &str = "terrace-windmill";

type KeycloakClient = CoreClient<
    EndpointSet,
    EndpointNotSet,
    EndpointNotSet,
    EndpointNotSet,
    EndpointSet,
    EndpointMaybeSet,
>;
type LoginResult<T> = Result<T, StatusCode>;

#[derive(PartialEq)]
struct Provider {
    issuer: String,
    origin: String,
    client_secret: String,
    subjects: HashMap<String, String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SubjectBindings {
    issuer: String,
    accounts: Vec<SubjectBinding>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SubjectBinding {
    email: String,
    subject: String,
}

#[derive(Deserialize)]
struct ProviderSetting {
    id: String,
    secret: String,
    org: String,
    pkce: bool,
}

struct Attempt {
    provider: Provider,
    state_hash: String,
    nonce: Nonce,
    verifier: PkceCodeVerifier,
    expiry: Instant,
}

#[derive(Deserialize)]
struct Callback {
    code: String,
    state: String,
}

static ATTEMPTS: LazyLock<Mutex<HashMap<String, Attempt>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));
static REQUESTS: Semaphore = Semaphore::const_new(8);
static HTTP: LazyLock<Option<reqwest::Client>> = LazyLock::new(|| {
    let path = std::env::var_os("SSL_CERT_FILE")?;
    let bundle = std::fs::read(path).ok()?;
    let certs = reqwest::Certificate::from_pem_bundle(&bundle).ok()?;
    if certs.is_empty() {
        return None;
    }
    reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never())
        .https_only(true)
        .tls_certs_only(certs)
        .connect_timeout(Duration::from_secs(3))
        .timeout(Duration::from_secs(7))
        .build()
        .ok()
});

pub(super) fn enabled() -> bool {
    std::env::var(ISSUER_ENV).is_ok_and(|issuer| !issuer.is_empty())
}

pub(super) fn routes() -> Router {
    Router::new().route("/login/keycloak", get(begin)).route(
        "/login_callback/keycloak",
        post(complete).layer(DefaultBodyLimit::max(4096)),
    )
}

pub(super) async fn list(Extension(db): Extension<DB>) -> Json<Value> {
    let providers = if Provider::load(&db).await.is_some() && HTTP.is_some() {
        json!([{ "type": "keycloak", "display_name": "Keycloak" }])
    } else {
        json!([])
    };
    Json(json!({ "oauth": providers, "saml": null, "auto_login": null }))
}

fn https_url(raw: &str) -> Option<Url> {
    let url = Url::parse(raw).ok()?;
    (url.scheme() == "https"
        && url.host_str().is_some()
        && url.port().is_none()
        && url.username().is_empty()
        && url.password().is_none()
        && url.query().is_none()
        && url.fragment().is_none()
        && url.as_str().trim_end_matches('/') == raw)
        .then_some(url)
}

fn approved_subjects(issuer: &str) -> Option<HashMap<String, String>> {
    let path = std::env::var_os("TERRACE_WINDMILL_KEYCLOAK_SUBJECTS_FILE")?;
    let metadata = std::fs::symlink_metadata(&path).ok()?;
    if !metadata.is_file() || metadata.uid() != 0 || metadata.mode() & 0o777 != 0o440 {
        return None;
    }
    let file = File::open(path).ok()?;
    let metadata = file.metadata().ok()?;
    if !metadata.is_file() || metadata.uid() != 0 || metadata.mode() & 0o777 != 0o440 {
        return None;
    }
    let mut bytes = Vec::new();
    file.take(MAX_SUBJECTS_FILE as u64 + 1)
        .read_to_end(&mut bytes)
        .ok()?;
    if bytes.len() > MAX_SUBJECTS_FILE {
        return None;
    }
    let bindings: SubjectBindings = serde_json::from_slice(&bytes).ok()?;
    if bindings.issuer != issuer || !(1..=10).contains(&bindings.accounts.len()) {
        return None;
    }
    let mut accounts = HashMap::new();
    let mut subjects = HashSet::new();
    for binding in bindings.accounts {
        if binding.email == RECOVERY_EMAIL
            || binding.email.len() > EMAIL_COLUMN_MAX_LEN
            || binding.email != binding.email.to_ascii_lowercase()
            || !VALID_EMAIL.is_match(&binding.email)
            || !(1..=255).contains(&binding.subject.len())
            || !binding.subject.bytes().all(|byte| byte.is_ascii_graphic())
            || !subjects.insert(binding.subject.clone())
            || accounts.insert(binding.email, binding.subject).is_some()
        {
            return None;
        }
    }
    Some(accounts)
}

impl Provider {
    fn load(db: &DB) -> BoxFuture<'static, Option<Self>> {
        let db = db.clone();
        Box::pin(async move {
            let mut connection = db.acquire().await.ok()?;
            Self::load_from(&mut connection).await
        })
    }

    fn load_from(connection: &mut sqlx::PgConnection) -> BoxFuture<'_, Option<Self>> {
        Box::pin(async move {
            let issuer = std::env::var(ISSUER_ENV).ok()?;
            let origin = std::env::var("BASE_URL").ok()?;
            if https_url(&issuer)?.path() != "/realms/terrace"
                || https_url(&origin)?.path() != "/"
                || !IS_SECURE.load(std::sync::atomic::Ordering::Relaxed)
                || windmill_api_auth::is_no_auth()
                || std::env::var("DISABLE_RESPONSE_LOGS").ok().as_deref() != Some("true")
            {
                return None;
            }
            // The final call uses the session transaction, holding both setting
            // rows until commit so policy changes cannot cross the session write.
            let query = "SELECT name, value FROM global_settings
                         WHERE name IN ($1, $2) ORDER BY name FOR SHARE";
            let settings: Vec<(String, Value)> = sqlx::query_as(query)
                .bind(REQUIRE_PREEXISTING_USER_FOR_OAUTH_SETTING.to_owned())
                .bind(OAUTH_SETTING.to_owned())
                .fetch_all(connection)
                .await
                .ok()?;
            let settings: HashMap<_, _> = settings.into_iter().collect();
            let approved_only = settings.get(REQUIRE_PREEXISTING_USER_FOR_OAUTH_SETTING)?;
            let providers = settings.get(OAUTH_SETTING)?.as_object()?;
            let settings: ProviderSetting =
                serde_json::from_value(providers.get("keycloak")?.clone()).ok()?;
            let subjects = approved_subjects(&issuer)?;
            (approved_only == &Value::Bool(true)
                && providers.len() == 1
                && settings.org == issuer
                && settings.pkce
                && settings.id == CLIENT_ID
                && (32..=4096).contains(&settings.secret.len()))
            .then_some(Self {
                issuer,
                origin,
                client_secret: settings.secret,
                subjects,
            })
        })
    }

    fn client(&self) -> BoxFuture<'static, LoginResult<KeycloakClient>> {
        let issuer_name = self.issuer.clone();
        let origin = self.origin.clone();
        let secret = self.client_secret.clone();
        Box::pin(async move {
            let issuer =
                IssuerUrl::new(issuer_name.clone()).map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
            let discovery = keycloak_http(issuer_name.clone());
            let metadata = CoreProviderMetadata::discover_async(issuer, &discovery)
                .await
                .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
            // Bind both browser and back-channel requests to the configured realm.
            let auth = AuthUrl::new(endpoint(&issuer_name, "auth"))
                .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
            let token = TokenUrl::new(endpoint(&issuer_name, "token"))
                .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
            if metadata.authorization_endpoint() != &auth
                || metadata.token_endpoint() != Some(&token)
            {
                return Err(StatusCode::SERVICE_UNAVAILABLE);
            }
            let redirect = RedirectUrl::new(format!("{origin}{CALLBACK}"))
                .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
            Ok(CoreClient::from_provider_metadata(
                metadata,
                ClientId::new(CLIENT_ID.to_string()),
                Some(ClientSecret::new(secret)),
            )
            .set_redirect_uri(redirect)
            .set_auth_type(AuthType::RequestBody)
            .set_token_uri(token))
        })
    }
}

fn endpoint(issuer: &str, name: &str) -> String {
    format!("{issuer}{KEYCLOAK_PATH}{name}")
}

fn keycloak_http(
    issuer: String,
) -> impl Fn(HttpRequest) -> BoxFuture<'static, std::io::Result<HttpResponse>> + Send + Sync {
    move |request| Box::pin(fetch_keycloak(issuer.clone(), request))
}

async fn fetch_keycloak(issuer: String, request: HttpRequest) -> std::io::Result<HttpResponse> {
    let failure = || std::io::Error::other("Keycloak request failed");
    let (head, body) = request.into_parts();
    let url = head.uri.to_string();
    let allowed = if head.method == Method::GET {
        url == format!("{issuer}/.well-known/openid-configuration")
            || url == endpoint(&issuer, "certs")
    } else {
        head.method == Method::POST && url == endpoint(&issuer, "token")
    };
    if !allowed {
        return Err(failure());
    }
    let mut upstream = HTTP
        .as_ref()
        .ok_or_else(failure)?
        .request(head.method, url)
        .headers(head.headers)
        .body(body)
        .send()
        .await
        .map_err(|_| failure())?;
    let mut response = http::Response::builder().status(upstream.status());
    *response.headers_mut().ok_or_else(failure)? = upstream.headers().clone();
    let mut received = Vec::new();
    while let Some(chunk) = upstream.chunk().await.map_err(|_| failure())? {
        if received.len() + chunk.len() > MAX_RESPONSE {
            return Err(failure());
        }
        received.extend_from_slice(&chunk);
    }
    response.body(received).map_err(|_| failure())
}

fn exchange_code(
    client: &KeycloakClient,
    issuer: String,
    code: String,
    pkce: PkceCodeVerifier,
) -> BoxFuture<'_, LoginResult<CoreTokenResponse>> {
    Box::pin(async move {
        let back_channel = keycloak_http(issuer);
        client
            .exchange_code(AuthorizationCode::new(code))
            .set_pkce_verifier(pkce)
            .request_async(&back_channel)
            .await
            .map_err(|_| StatusCode::UNAUTHORIZED)
    })
}

fn attempt_cookie(value: String, age: time::Duration) -> Cookie<'static> {
    Cookie::build((COOKIE, value))
        .path("/")
        .secure(true)
        .http_only(true)
        .same_site(SameSite::Lax)
        .max_age(age)
        .build()
}

fn remember(browser_key: &str, attempt: Attempt, now: Instant) -> LoginResult<()> {
    let mut attempts = ATTEMPTS
        .lock()
        .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
    attempts.retain(|_, existing| existing.expiry > now);
    if attempts.len() >= MAX_ATTEMPTS {
        return Err(StatusCode::TOO_MANY_REQUESTS);
    }
    attempts.insert(hash_token(browser_key), attempt);
    Ok(())
}

fn consume(browser_key: &str, state: &str, now: Instant) -> LoginResult<Attempt> {
    let mut attempts = ATTEMPTS
        .lock()
        .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
    let key = hash_token(browser_key);
    let hash = hash_token(state);
    if attempts
        .get(&key)
        .is_some_and(|attempt| attempt.expiry > now && attempt.state_hash == hash)
    {
        return attempts.remove(&key).ok_or(StatusCode::UNAUTHORIZED);
    }
    Err(StatusCode::UNAUTHORIZED)
}

async fn begin(Extension(db): Extension<DB>, cookies: Cookies) -> LoginResult<Response> {
    let _permit = REQUESTS
        .try_acquire()
        .map_err(|_| StatusCode::TOO_MANY_REQUESTS)?;
    let provider = Provider::load(&db).await.ok_or(StatusCode::NOT_FOUND)?;
    let client = provider.client().await?;
    let (challenge, verifier) = PkceCodeChallenge::new_random_sha256();
    let (url, state, nonce) = client
        .authorize_url(
            CoreAuthenticationFlow::AuthorizationCode,
            CsrfToken::new_random,
            Nonce::new_random,
        )
        .add_scope(Scope::new("email".into()))
        .set_pkce_challenge(challenge)
        .url();
    let location =
        HeaderValue::from_str(url.as_str()).map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
    let browser_key = CsrfToken::new_random().secret().to_string();
    let now = Instant::now();
    remember(
        &browser_key,
        Attempt {
            provider,
            state_hash: hash_token(state.secret()),
            nonce,
            verifier,
            expiry: now + LIFETIME,
        },
        now,
    )?;
    cookies.add(attempt_cookie(
        browser_key,
        time::Duration::seconds(LIFETIME.as_secs() as i64),
    ));
    Ok((
        StatusCode::SEE_OTHER,
        [
            (LOCATION, location),
            (CACHE_CONTROL, HeaderValue::from_static("no-store")),
            (REFERRER_POLICY, HeaderValue::from_static("no-referrer")),
        ],
    )
        .into_response())
}

async fn complete(
    Extension(db): Extension<DB>,
    cookies: Cookies,
    Json(callback): Json<Callback>,
) -> LoginResult<Response> {
    if callback.code.is_empty() || callback.code.len() > 2048 || callback.state.len() != 22 {
        return Err(StatusCode::UNAUTHORIZED);
    }
    let _permit = REQUESTS
        .try_acquire()
        .map_err(|_| StatusCode::TOO_MANY_REQUESTS)?;
    let cookie = cookies.get(COOKIE).ok_or(StatusCode::UNAUTHORIZED)?;
    let attempt = consume(cookie.value(), &callback.state, Instant::now())?;
    cookies.add(attempt_cookie(String::new(), time::Duration::ZERO));
    let provider = Provider::load(&db).await.ok_or(StatusCode::UNAUTHORIZED)?;
    if provider != attempt.provider {
        return Err(StatusCode::UNAUTHORIZED);
    }
    let client = provider.client().await?;
    let tokens = exchange_code(
        &client,
        provider.issuer.clone(),
        callback.code,
        attempt.verifier,
    )
    .await?;
    let verifier = client
        .id_token_verifier()
        .set_allowed_algs([CoreJwsSigningAlgorithm::RsaSsaPkcs1V15Sha256]);
    let claims = tokens
        .id_token()
        .ok_or(StatusCode::UNAUTHORIZED)?
        .claims(&verifier, &attempt.nonce)
        .map_err(|_| StatusCode::UNAUTHORIZED)?;
    // Keycloak has verified this person. Record every outcome from here on.
    // Earlier failures carry no trusted identity and never reach the database.
    let subject = claims.subject().as_str();
    let Some(email) = claims
        .email()
        .filter(|_| claims.email_verified() == Some(true))
        .map(|email| email.as_str().to_ascii_lowercase())
    else {
        return deny(&db, "email-not-verified", None, subject).await;
    };
    if email == RECOVERY_EMAIL
        || email.len() > EMAIL_COLUMN_MAX_LEN
        || !VALID_EMAIL.is_match(&email)
        || provider.subjects.get(&email).map(String::as_str) != Some(subject)
    {
        return deny(&db, "not-bound", Some(&email), subject).await;
    }
    let login = VerifiedLogin {
        email: email.clone(),
        subject: subject.to_owned(),
        expiry: attempt.expiry,
    };
    match create_approved_session(db.clone(), provider, login, cookies).await {
        Err(StatusCode::UNAUTHORIZED) => {
            return deny(&db, "not-approved", Some(&email), subject).await;
        }
        result => result?,
    }
    Ok((StatusCode::OK, [(CACHE_CONTROL, "no-store")]).into_response())
}

struct VerifiedLogin {
    email: String,
    subject: String,
    expiry: Instant,
}

/// Appends to the login audit. The application role may only insert these
/// columns. PostgreSQL supplies the time, and the table belongs to `postgres`.
fn record_login<'a>(
    connection: &'a mut sqlx::PgConnection,
    outcome: &'static str,
    reason: &'static str,
    email: Option<&str>,
    subject: &str,
) -> BoxFuture<'a, LoginResult<()>> {
    let bounded = |text: &str| text.chars().take(255).collect::<String>();
    let (email, subject) = (email.map(bounded), bounded(subject));
    Box::pin(async move {
        sqlx::query(
            "INSERT INTO terrace_audit.windmill_login (outcome, reason, email, subject)
             VALUES ($1, $2, $3, $4)",
        )
        .bind(outcome.to_owned())
        .bind(reason.to_owned())
        .bind(email)
        .bind(subject)
        .execute(connection)
        .await
        .map(|_| ())
        .map_err(|_| {
            tracing::error!("Terrace Windmill login audit is not writable");
            StatusCode::SERVICE_UNAVAILABLE
        })
    })
}

/// Records a refused sign-in. It stays refused when the audit is unavailable.
fn deny(
    db: &DB,
    reason: &'static str,
    email: Option<&str>,
    subject: &str,
) -> BoxFuture<'static, LoginResult<Response>> {
    let (db, email, subject) = (db.clone(), email.map(str::to_owned), subject.to_owned());
    Box::pin(async move {
        let mut connection = db
            .acquire()
            .await
            .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
        record_login(&mut connection, "denied", reason, email.as_deref(), &subject).await?;
        Err(StatusCode::UNAUTHORIZED)
    })
}

fn create_approved_session(
    db: DB,
    provider: Provider,
    login: VerifiedLogin,
    cookies: Cookies,
) -> BoxFuture<'static, LoginResult<()>> {
    Box::pin(async move {
        let VerifiedLogin {
            email,
            subject,
            expiry,
        } = login;
        let unavailable = |_| StatusCode::SERVICE_UNAVAILABLE;
        let mut tx = db.begin().await.map_err(unavailable)?;
        if Provider::load_from(&mut tx).await.as_ref() != Some(&provider) {
            return Err(StatusCode::UNAUTHORIZED);
        }
        // Hold the account lock through the native session write. Offboarding
        // either disables it before this check or removes the newly created token.
        let super_admin: bool = sqlx::query_scalar(
            "SELECT super_admin FROM password WHERE email = $1 AND disabled = false
             AND login_type = 'keycloak' FOR UPDATE",
        )
        .bind(email.clone())
        .fetch_optional(&mut *tx)
        .await
        .map_err(unavailable)?
        .ok_or(StatusCode::UNAUTHORIZED)?;
        let (accounts, sso): (i64, i64) = sqlx::query_as(
            "SELECT count(*), count(*) FILTER (WHERE login_type != 'password') FROM password",
        )
        .fetch_one(&mut *tx)
        .await
        .map_err(unavailable)?;
        // Waiting for policy and account locks consumes the same login deadline.
        if accounts > 50 || sso > 10 || expiry <= Instant::now() {
            return Err(StatusCode::UNAUTHORIZED);
        }
        native_session(&email, super_admin, &mut tx, cookies)
            .await
            .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
        // The session and its audit row commit together or not at all.
        record_login(&mut tx, "granted", "approved", Some(&email), &subject).await?;
        tx.commit().await.map_err(unavailable)
    })
}

fn native_session<'a>(
    email: &'a str,
    super_admin: bool,
    tx: &'a mut sqlx::Transaction<'static, sqlx::Postgres>,
    cookies: Cookies,
) -> BoxFuture<'a, windmill_common::error::Result<String>> {
    Box::pin(crate::users::create_session_token(
        email,
        super_admin,
        None::<&'static [String]>,
        false,
        tx,
        cookies,
    ))
}
