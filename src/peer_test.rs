use super::*;
use crate::storage::Db;
use std::io::Write;

struct Phone {
    sock: UdpSocket,
    key: LessSafeKey,
    addr: SocketAddr,
    sid: u32,
    count: u32,
}
impl Phone {
    fn send(&mut self, kind: u8, stream: u32, seq: u32, bytes: &[u8]) {
        self.count += 1;
        let mut hdr = vec![0xa7, kind, 0, 0];
        for n in [self.sid, stream, seq, self.count] {
            hdr.extend(n.to_be_bytes());
        }
        let mut nonce = [0u8; 12];
        nonce[4..8].copy_from_slice(&hdr[4..8]);
        nonce[8..].copy_from_slice(&hdr[16..]);
        let mut data = bytes.to_vec();
        self.key
            .seal_in_place_append_tag(
                Nonce::assume_unique_for_key(nonce),
                Aad::from(&hdr),
                &mut data,
            )
            .unwrap();
        hdr.extend(data);
        self.sock.send_to(&hdr, self.addr).unwrap();
    }
    fn recv(&self, kind: u8) -> Vec<u8> {
        let mut b = [0u8; 2048];
        for _ in 0..25 {
            let n = self.sock.recv(&mut b).unwrap();
            if b[1] != kind {
                continue;
            }
            assert_eq!(&b[..4], &[0xa7, kind, 1, 0]);
            let mut nonce = [0u8; 12];
            nonce[0] = 1;
            nonce[4..8].copy_from_slice(&self.sid.to_be_bytes());
            nonce[8..].copy_from_slice(&b[16..20]);
            let (hdr, body) = b[..n].split_at_mut(20);
            return self
                .key
                .open_in_place(Nonce::assume_unique_for_key(nonce), Aad::from(&*hdr), body)
                .unwrap()
                .to_vec();
        }
        panic!("missing packet")
    }
}
#[test]
fn mobile_v1_loopback() {
    let dir = tempfile::tempdir().unwrap();
    let db = Db::open(dir.path().to_owned(), None, dir.path().to_owned()).unwrap();
    let conv = db.one("SELECT id FROM conversations LIMIT 1", []).unwrap();
    let (_guard, resp) = start(
        &db,
        "phone".into(),
        &json!({}),
        "http://127.0.0.1:18765",
        false,
    )
    .unwrap();
    let key = STANDARD.decode(st(&resp, "key")).unwrap();
    let addr = SocketAddr::from((
        [127, 0, 0, 1],
        resp["candidates"][0][1].as_u64().unwrap() as u16,
    ));
    let sock = UdpSocket::bind("127.0.0.1:0").unwrap();
    sock.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
    let mut phone = Phone {
        sock,
        key: LessSafeKey::new(UnboundKey::new(&AES_256_GCM, &key).unwrap()),
        addr,
        sid: resp["sid"].as_u64().unwrap() as u32,
        count: 0,
    };
    phone.send(1, 0, 0, b"PUNCH");
    assert_eq!(phone.recv(2), b"ACK");
    let file = dir.path().join("attachments/test.txt");
    File::create(&file).unwrap().write_all(b"hello").unwrap();
    phone.send(
        10,
        1,
        0,
        json!({"path":file,"conv_id":conv["id"]})
            .to_string()
            .as_bytes(),
    );
    let meta: V = serde_json::from_slice(&phone.recv(11)).unwrap();
    assert_eq!(meta["size"], 5);
    assert_eq!(phone.recv(12), b"hello");
    phone.send(14, 1, 0, b"");
    phone.send(
        20,
        2,
        0,
        json!({"name":"copy.txt","size":1204,"conv_id":conv["id"]})
            .to_string()
            .as_bytes(),
    );
    assert!(serde_json::from_slice::<V>(&phone.recv(21)).unwrap()["ok"] == true);
    phone.send(12, 2, 1, b"rust");
    phone.send(12, 2, 0, &[32; 1200]);
    phone.send(22, 2, 0, b"{}");
    let uploaded: V = serde_json::from_slice(&phone.recv(23)).unwrap();
    assert_eq!(uploaded["size"], 1204);
    assert!(
        std::fs::read(st(&uploaded, "path"))
            .unwrap()
            .ends_with(b"rust")
    );
    phone.send(5, 0, 0, b"");
}
