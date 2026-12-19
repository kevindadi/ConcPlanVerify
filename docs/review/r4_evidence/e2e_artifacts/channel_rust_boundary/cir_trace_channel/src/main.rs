mod cir_trace {
    pub struct Channel<T> { _p: std::marker::PhantomData<T> }
    impl<T> Channel<T> {
        pub fn new(_cap: usize) -> Self { Self { _p: std::marker::PhantomData } }
        pub fn send(&self, _v: T) {}
        pub fn recv(&self) -> T { unreachable!() }
    }
}
struct Shared { q: cir_trace::Channel<i32> }
fn producer(s: std::sync::Arc<Shared>) { s.q.send(1); }
fn consumer(s: std::sync::Arc<Shared>) { let _v = s.q.recv(); }
fn main() {
    let s = std::sync::Arc::new(Shared { q: cir_trace::Channel::new(1) });
    let s1 = std::sync::Arc::clone(&s);
    let s2 = std::sync::Arc::clone(&s);
    let h1 = std::thread::spawn(move || producer(s1));
    let h2 = std::thread::spawn(move || consumer(s2));
    h1.join().unwrap();
    h2.join().unwrap();
}
