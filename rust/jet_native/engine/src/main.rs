use jet_engine::{Engine, Fault};
use serde_json::{json, Value};
use std::{fs, path::PathBuf};
fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args_os().skip(1).map(PathBuf::from).collect();
    if args.len() != 2 {
        return Err("offline replay requires ORT library and fixture directory".into());
    }
    let root = &args[1];
    let c: Value = serde_json::from_slice(&fs::read(root.join("contract.json"))?)?;
    let mut engine = Engine::load(&args[0], root, &c, false)?;
    let frames: Vec<_> = (0..12)
        .map(|n| fs::read(root.join(format!("{n}.bin"))))
        .collect::<Result<_, _>>()?;
    let mut rows = vec![];
    let paired = std::env::var_os("JET_PAIR_SYNC").is_some();
    if paired {
        println!("ready");
    }
    for i in [0, 1].into_iter().chain(0..12) {
        if paired {
            let mut trigger = String::new();
            std::io::stdin().read_line(&mut trigger)?;
            if trigger.trim() != i.to_string() {
                return Err("incorrect frame request".into());
            }
        }
        let t = engine
            .step(&frames[i], i == 0 || i == 10)
            .map_err(|e| format!("{e:?}"))?;
        rows.push(json!({"frame":i,"prep":t.prep,"engine":t.engine,"feedback":t.feedback,"total":t.total,"hashes":engine.hashes()}));
        if paired {
            println!("{}", rows.last().unwrap());
        }
    }
    if rows[2]["hashes"] != rows[12]["hashes"] {
        return Err("reset mismatch".into());
    }
    let mut bad = frames[0].clone();
    bad[jet_engine::IMAGE..jet_engine::IMAGE + 4].copy_from_slice(&f32::NAN.to_le_bytes());
    assert!(matches!(engine.step(&bad, false), Err(Fault::NonFinite)));
    assert!(matches!(
        engine.step(&bad[..bad.len() - 1], false),
        Err(Fault::BadFrame)
    ));
    engine
        .step(&frames[0], false)
        .map_err(|e| format!("recovery: {e:?}"))?;
    if rows[2]["hashes"] != json!(engine.hashes()) {
        return Err("nonfinite recovery mismatch".into());
    }
    if !paired {
        println!("{}", serde_json::to_string(&rows[2..])?);
    }
    Ok(())
}
