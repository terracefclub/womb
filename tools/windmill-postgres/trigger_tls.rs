//! Isolated PostgreSQL 18 TLS/replication integration smoke for Windmill 1.917.0.
//!
//! Copy into `backend/windmill-trigger-postgres/tests/trigger_tls.rs` only in
//! the private candidate source before the already-authorized test build.
//! This test expects an isolated loopback PostgreSQL instance and does not
//! print connection values, passwords, certificate bytes, or query contents.
//!
//! Required environment: TERRACE_TEST_PG_USER, TERRACE_TEST_PG_DATABASE,
//! TERRACE_TEST_PG_PORT, TERRACE_TEST_PG_PASSWORD_FILE,
//! TERRACE_TEST_PG_CA_FILE, TERRACE_TEST_PG_WRONG_CA_FILE. The three file
//! variables point to private regular UTF-8 files with mode 0600. The password
//! file contains the valid password with an optional final newline; the CA
//! file contains the server's CA chain, and the wrong-CA file contains a
//! different valid CA. The server certificate must have IP SAN 127.0.0.1.

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use rust_postgres::SimpleQueryMessage;
use windmill_trigger_postgres::{
    create_logical_replication_slot, get_raw_postgres_connection, Postgres,
};

const HOST: &str = "127.0.0.1";
const CONNECT_TIMEOUT: Duration = Duration::from_secs(8);
const QUERY_TIMEOUT: Duration = Duration::from_secs(5);

fn input(name: &str) -> String {
    match std::env::var(name) {
        Ok(value) if !value.is_empty() => value,
        _ => panic!("input-env-{name}"),
    }
}

fn private_text_file(name: &str, maximum: u64) -> String {
    let path = PathBuf::from(input(name));
    let metadata = match fs::symlink_metadata(&path) {
        Ok(value) => value,
        Err(_) => panic!("input-file-{name}"),
    };
    assert!(metadata.file_type().is_file(), "input-file-type-{name}");
    assert!(metadata.len() > 0 && metadata.len() <= maximum, "input-file-size-{name}");
    assert!(metadata.permissions().mode() & 0o777 == 0o600, "input-file-mode-{name}");
    match fs::read_to_string(path) {
        Ok(value) => value,
        Err(_) => panic!("input-file-text-{name}"),
    }
}

fn connection_config(password: String, ca_pem: String) -> Postgres {
    let port = match input("TERRACE_TEST_PG_PORT").parse::<u16>() {
        Ok(value) if value != 0 => value,
        _ => panic!("input-port"),
    };
    let user = input("TERRACE_TEST_PG_USER");
    let dbname = input("TERRACE_TEST_PG_DATABASE");
    assert!(user.len() <= 128, "input-user-length");
    assert!(dbname.len() <= 128, "input-database-length");

    Postgres {
        user,
        password,
        host: HOST.to_owned(),
        port: Some(port),
        dbname,
        sslmode: "verify-full".to_owned(),
        root_certificate_pem: Some(ca_pem),
        options: None,
    }
}

async fn try_connect(config: &Postgres, logical_mode: bool) -> bool {
    let attempt = tokio::time::timeout(
            CONNECT_TIMEOUT,
            get_raw_postgres_connection(config, logical_mode),
        )
        .await;
    match attempt { Ok(result) => result.is_ok(), Err(_) => panic!("unexpected-timeout") }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn verify_full_tls_auth_and_logical_slot() {
    let mut password = private_text_file("TERRACE_TEST_PG_PASSWORD_FILE", 16 * 1024);
    while password.ends_with('\n') || password.ends_with('\r') {
        password.pop();
    }
    assert!(!password.is_empty(), "input-password-empty");

    let good_ca = private_text_file("TERRACE_TEST_PG_CA_FILE", 1024 * 1024);
    let wrong_ca = private_text_file("TERRACE_TEST_PG_WRONG_CA_FILE", 1024 * 1024);
    assert!(good_ca != wrong_ca, "input-ca-files-must-differ");

    // Keep a syntactically distinct but guaranteed-invalid password in memory.
    // It is never written to the environment or included in a panic message.
    let wrong_password = format!("{password}__terrace_wrong_password_case");

    let bad_ca_config = connection_config(password.clone(), wrong_ca);
    assert!(
        !try_connect(&bad_ca_config, false).await,
        "wrong-ca-rejected"
    );

    let bad_password_config = connection_config(wrong_password, good_ca.clone());
    assert!(
        !try_connect(&bad_password_config, false).await,
        "wrong-password-rejected"
    );

    let verified_config = connection_config(password, good_ca);
    let verified_client = match tokio::time::timeout(
        CONNECT_TIMEOUT,
        get_raw_postgres_connection(&verified_config, false),
    )
    .await
    {
        Ok(Ok(client)) => client,
        _ => panic!("verify-full-connection"),
    };
    let ssl_row = match tokio::time::timeout(
        QUERY_TIMEOUT,
        verified_client.query_one(
            "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()",
            &[],
        ),
    )
    .await
    {
        Ok(Ok(row)) => row,
        _ => panic!("verify-full-pg-stat-ssl-query"),
    };
    let ssl = ssl_row.try_get::<_, bool>(0);
    assert!(matches!(ssl, Ok(true)), "verify-full-tls-active");

    let logical_client = match tokio::time::timeout(
        CONNECT_TIMEOUT,
        get_raw_postgres_connection(&verified_config, true),
    )
    .await
    {
        Ok(Ok(client)) => client,
        _ => panic!("logical-mode-connection"),
    };
    let identify_messages = match tokio::time::timeout(
        QUERY_TIMEOUT,
        logical_client.simple_query("IDENTIFY_SYSTEM"),
    )
    .await
    {
        Ok(Ok(messages)) => messages,
        _ => panic!("logical-identify-system"),
    };
    assert!(
        identify_messages
            .iter()
            .any(|message| matches!(message, SimpleQueryMessage::Row(_))),
        "logical-identify-system-row"
    );

    let nonce = match SystemTime::now().duration_since(UNIX_EPOCH) {
        Ok(value) => value.as_nanos(),
        Err(_) => panic!("slot-name-clock"),
    };
    let slot_name = format!("terrace_tls_{}_{}", std::process::id(), nonce);
    let create_result = tokio::time::timeout(
        QUERY_TIMEOUT,
        create_logical_replication_slot(&verified_client, &slot_name),
    )
    .await;

    let plugin_ok = if create_result.as_ref().map_or(false, |result| result.is_ok()) {
        match tokio::time::timeout(
            QUERY_TIMEOUT,
            verified_client.query_one(
                "SELECT plugin, slot_type FROM pg_replication_slots WHERE slot_name = $1",
                &[&slot_name],
            ),
        )
        .await
        {
            Ok(Ok(row)) => {
                let plugin = row.try_get::<_, Option<String>>(0);
                let slot_type = row.try_get::<_, String>(1);
                matches!((plugin, slot_type), (Ok(Some(plugin)), Ok(slot_type))
                    if plugin == "pgoutput" && slot_type == "logical")
            }
            _ => false,
        }
    } else {
        false
    };

    // Always attempt cleanup before asserting slot creation, including when
    // the create helper returned an error after the server made the slot.
    let drop_command = format!("DROP_REPLICATION_SLOT {slot_name}");
    let drop_result = tokio::time::timeout(
        QUERY_TIMEOUT,
        logical_client.simple_query(&drop_command),
    )
    .await;
    assert!(matches!(create_result, Ok(Ok(()))), "logical-pgoutput-slot-created");
    assert!(plugin_ok, "logical-pgoutput-slot-plugin");
    assert!(matches!(drop_result, Ok(Ok(_))), "logical-slot-cleaned");
}
