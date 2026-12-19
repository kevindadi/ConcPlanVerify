use std::sync::{Arc, Mutex};
struct Shared { a: Mutex<i32>, b: Mutex<i32> }
fn w1(s: Arc<Shared>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }
fn w2(s: Arc<Shared>) { let _b = s.b.lock().unwrap(); let _a = s.a.lock().unwrap(); }
fn main() {
    let s = Arc::new(Shared { a: Mutex::new(0), b: Mutex::new(0) });
    let s1 = Arc::clone(&s);
    let s2 = Arc::clone(&s);
    let h1 = std::thread::spawn(move || w1(s1));
    let h2 = std::thread::spawn(move || w2(s2));
    h1.join().unwrap();
    h2.join().unwrap();
}
