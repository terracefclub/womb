#[cfg(test)]
mod backport_regression_tests {
    use super::*;
    use bytes::{BufMut, BytesMut};
    use postgres_protocol::message::backend::Message;

    fn data_row(fields: &[Option<&[u8]>]) -> DataRowBody {
        let body_len = 2 + fields
            .iter()
            .map(|field| 4 + field.map_or(0, |value| value.len()))
            .sum::<usize>();
        let mut message = BytesMut::with_capacity(5 + body_len);
        message.put_u8(b'D');
        message.put_u32((4 + body_len) as u32);
        message.put_u16(fields.len() as u16);
        for field in fields {
            match field {
                Some(value) => {
                    message.put_i32(value.len() as i32);
                    message.put_slice(value);
                }
                None => message.put_i32(-1),
            }
        }

        match Message::parse(&mut message).unwrap().unwrap() {
            Message::DataRow(body) => body,
            _ => panic!("synthetic frame must parse as DataRow"),
        }
    }

    fn column(name: &str) -> Column {
        Column {
            name: name.to_string(),
            table_oid: None,
            column_id: None,
            r#type: Type::TEXT,
        }
    }

    #[test]
    fn accepts_a_valid_extended_query_row() {
        let statement = Statement::unnamed(vec![], vec![column("value")]);
        let row = Row::new(statement, data_row(&[Some(b"ok")])).unwrap();
        assert_eq!(row.try_get::<_, String>(0).unwrap(), "ok");
    }

    #[test]
    fn rejects_a_data_row_with_too_few_extended_query_fields() {
        let statement = Statement::unnamed(vec![], vec![column("value")]);
        assert!(Row::new(statement, data_row(&[])).is_err());
    }

    #[test]
    fn accepts_a_valid_simple_query_row() {
        let columns: Arc<[SimpleColumn]> = vec![SimpleColumn::new("value".to_string())].into();
        let row = SimpleQueryRow::new(columns, data_row(&[Some(b"ok")])).unwrap();
        assert_eq!(row.try_get(0).unwrap(), Some("ok"));
    }

    #[test]
    fn rejects_a_data_row_with_too_few_simple_query_fields() {
        let columns: Arc<[SimpleColumn]> = vec![SimpleColumn::new("value".to_string())].into();
        assert!(SimpleQueryRow::new(columns, data_row(&[])).is_err());
    }

    #[test]
    fn rejects_a_data_row_with_too_many_extended_query_fields() {
        let statement = Statement::unnamed(vec![], vec![column("value")]);
        assert!(Row::new(statement, data_row(&[Some(b"one"), Some(b"two")])).is_err());
    }

    #[test]
    fn rejects_a_data_row_with_too_many_simple_query_fields() {
        let columns: Arc<[SimpleColumn]> = vec![SimpleColumn::new("value".to_string())].into();
        assert!(SimpleQueryRow::new(columns, data_row(&[Some(b"one"), Some(b"two")])).is_err());
    }
}
