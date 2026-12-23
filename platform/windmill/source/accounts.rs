// SPDX-License-Identifier: AGPL-3.0-only
//
// First-install account handlers for the public source build. The routes in
// `users.rs` authenticate the caller and refuse job tokens before calling here.

use argon2::{Argon2, PasswordHasher};
use http::StatusCode;
use windmill_common::{
    db::DB,
    error::{Error, Result},
    usernames::generate_instance_wide_unique_username,
    users::{EMAIL_COLUMN_MAX_LEN, VALID_EMAIL, refuse_reserved_email},
};

use crate::{db::ApiAuthed, users::NewUser};

const PASSWORD_BYTES: std::ops::RangeInclusive<usize> = 32..=4096;
const NAME_MAX: usize = 100;
/// The sign-in handler refuses every session above this many accounts.
const MAX_ACCOUNTS: i64 = 50;

fn hash(argon2: &Argon2<'_>, password: &str) -> Result<String> {
    if !PASSWORD_BYTES.contains(&password.len()) {
        return Err(Error::BadRequest(
            "Passwords must have between 32 and 4096 bytes".to_string(),
        ));
    }
    argon2
        .hash_password(password.as_bytes())
        .map(|hash| hash.to_string())
        .map_err(|_| Error::internal_err("Password hashing failed".to_string()))
}

/// Creates a password account. Bootstrap assigns the Keycloak login type next.
pub(super) async fn create(
    authed: &ApiAuthed,
    db: &DB,
    argon2: &Argon2<'_>,
    user: NewUser,
) -> Result<(StatusCode, String)> {
    windmill_api_auth::require_super_admin(db, authed).await?;
    let email = user.email.to_ascii_lowercase();
    refuse_reserved_email(&email)?;
    if email.len() > EMAIL_COLUMN_MAX_LEN || !VALID_EMAIL.is_match(&email) {
        return Err(Error::BadRequest("Invalid email address".to_string()));
    }
    if user.login_type.as_deref().is_some_and(|kind| kind != "password") {
        return Err(Error::BadRequest(
            "Accounts are created with a password login type".to_string(),
        ));
    }
    if [&user.name, &user.company]
        .into_iter()
        .flatten()
        .any(|text| text.chars().count() > NAME_MAX)
    {
        return Err(Error::BadRequest("Name or company is too long".to_string()));
    }
    let password_hash = hash(argon2, user.password.as_deref().unwrap_or_default())?;

    let mut tx = db.begin().await?;
    // Serialize concurrent creation so the account limit holds.
    sqlx::query("LOCK TABLE password IN SHARE ROW EXCLUSIVE MODE")
        .execute(&mut *tx)
        .await?;
    let accounts: i64 = sqlx::query_scalar("SELECT count(*) FROM password")
        .fetch_one(&mut *tx)
        .await?;
    if accounts >= MAX_ACCOUNTS {
        return Err(Error::BadRequest("Account limit reached".to_string()));
    }
    // Workspace membership needs an instance-wide username. An earlier
    // invitation may already have reserved one.
    let reserved: Option<String> =
        sqlx::query_scalar("DELETE FROM pending_user WHERE email = $1 RETURNING username")
            .bind(&email)
            .fetch_optional(&mut *tx)
            .await?;
    let username = match reserved {
        Some(username) => username,
        None => generate_instance_wide_unique_username(&mut tx, &email).await?,
    };
    let created = sqlx::query(
        "INSERT INTO password (email, password_hash, login_type, super_admin, verified, name, company, username)
         VALUES ($1, $2, 'password', $3, true, $4, $5, $6) ON CONFLICT (email) DO NOTHING",
    )
    .bind(&email)
    .bind(password_hash)
    .bind(user.super_admin)
    .bind(user.name)
    .bind(user.company)
    .bind(username)
    .execute(&mut *tx)
    .await?
    .rows_affected();
    if created != 1 {
        return Err(Error::BadRequest("Account already exists".to_string()));
    }
    tx.commit().await?;
    Ok((StatusCode::CREATED, format!("email {email} created")))
}

/// Rotates the password of an existing password account. Keycloak accounts
/// cannot gain a second credential here. The route then ends other sessions.
pub(super) async fn set_password(
    db: &DB,
    argon2: &Argon2<'_>,
    email: &str,
    password: &str,
) -> Result<String> {
    let password_hash = hash(argon2, password)?;
    let updated = sqlx::query(
        "UPDATE password SET password_hash = $1 WHERE email = $2 AND login_type = 'password'",
    )
    .bind(password_hash)
    .bind(email)
    .execute(db)
    .await?
    .rows_affected();
    if updated != 1 {
        return Err(Error::BadRequest(
            "Only password accounts have a password to change".to_string(),
        ));
    }
    Ok("password updated".to_string())
}
