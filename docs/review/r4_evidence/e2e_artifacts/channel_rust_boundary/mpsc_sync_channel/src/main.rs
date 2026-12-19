fn main() {
    let (tx, rx) = std::sync::mpsc::sync_channel::<i32>(1);
    let h1 = std::thread::spawn(move || { tx.send(1).unwrap(); });
    let h2 = std::thread::spawn(move || { let _v = rx.recv().unwrap(); });
    h1.join().unwrap();
    h2.join().unwrap();
}
