fn main() -> Result<(), String> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    if args.len() != 3 {
        return Err("usage: prepare PROFILE SOURCE_ONNX CACHE".into());
    }
    let root = jet_engine::profile::prepare(&args[0], args[1].as_ref(), args[2].as_ref())?;
    println!("{}", root.display());
    Ok(())
}
