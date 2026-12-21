#[cfg(test)]
mod backport_regression_tests {
    use crate::authentication::sasl::{ChannelBinding, ScramSha256};
    use crate::types::{hstore_from_sql, hstore_to_sql};
    use bytes::BytesMut;
    use fallible_iterator::FallibleIterator;
    use std::str;

    #[test]
    fn scram_iteration_limit() {
        for iterations in [100_000, 100_001] {
            let mut scram = ScramSha256::new(b"fixture", ChannelBinding::unsupported());
            let initial = str::from_utf8(scram.message()).unwrap();
            let nonce = initial.split_once(",r=").unwrap().1;
            let response = format!("r={nonce}server,s=c2FsdA==,i={iterations}");
            let result = scram.update(response.as_bytes());
            if iterations == 100_000 {
                result.unwrap();
            } else {
                assert_eq!(
                    result.unwrap_err().to_string(),
                    "SCRAM iteration count exceeds the maximum allowed"
                );
            }
        }
    }

    #[test]
    fn hstore_rejects_truncated_keys_and_values() {
        let mut encoded = BytesMut::new();
        hstore_to_sql([("k", Some("v"))], &mut encoded).unwrap();
        assert_eq!(
            hstore_from_sql(&encoded).unwrap().next().unwrap(),
            Some(("k", Some("v")))
        );
        for (offset, message) in [(4, "invalid key length"), (9, "invalid value length")] {
            let mut invalid = encoded.clone();
            invalid[offset..offset + 4].copy_from_slice(&20i32.to_be_bytes());
            assert_eq!(
                hstore_from_sql(&invalid)
                    .unwrap()
                    .next()
                    .unwrap_err()
                    .to_string(),
                message
            );
        }
    }
}
