use jet_display::{Packet, Reader};

const CRITICAL: &[u8] = include_bytes!("fixtures/critical.packet");
const CLEAR: &[u8] = include_bytes!("fixtures/clear.packet");
const FAR: &[u8] = include_bytes!("fixtures/far.packet");
const REVERSE: &[u8] = include_bytes!("fixtures/reverse.packet");
const OLD: &[u8] = include_bytes!("fixtures/old-motion.packet");
const BLANK: &[u8] = include_bytes!("fixtures/blank-red.packet");

#[test]
fn authentic_cereal_fields_and_distinct_warning_leases() {
    let packet = Packet::parse(CRITICAL, 100.0).unwrap();
    let mut read = Reader::default();
    let start = read.classify(Some(&packet), 100.03);
    assert!(start.pv5 && start.onroad == Some(true));
    assert_eq!(start.speed, Some(86.4));
    assert_eq!(start.gear, Some("D"));
    assert_eq!(start.bsd, [true, true]); // OEM left and independent right 40ms remaining.
    assert_eq!(start.bsd_bracket, [true, true]);
    assert_eq!(start.model_frame_id, Some(1932));
    assert_eq!(start.path, [[0., 0.], [10., 0.1], [20., 0.2]]);
    assert_eq!(start.battery.soc, Some(64.2));
    assert_eq!(start.battery.power, Some(-11.25));
    let alert = start.alert.unwrap();
    assert_eq!(alert.status, 2);
    assert_eq!(alert.title, "즉시 직접 운전하세요");
    assert_eq!(alert.detail, "Lane departure and blind spot");
    let expired = read.classify(Some(&packet), 100.211);
    assert!(expired.alert.is_none()); // Queue time charged before the relay.
    assert_eq!(expired.bsd, [true, false]);
    assert!(read.classify(Some(&packet), 100.50).speed.is_none());
    assert!(!read.classify(Some(&packet), 100.50).packet_fresh);
}

#[test]
fn clears_critical_as_soon_as_preferred_service_clears() {
    let first = Packet::parse(CRITICAL, 100.0).unwrap();
    let clear = Packet::parse(CLEAR, 100.0).unwrap();
    let mut read = Reader::default();
    assert!(read.classify(Some(&first), 100.02).alert.is_some());
    let frame = read.classify(Some(&clear), 100.065);
    assert!(frame.alert.is_none());
    assert_eq!(frame.ldw, [false, true]);
    assert_eq!(
        read.classify(Some(&clear), 100.231).bsd_bracket,
        [false, false]
    );
}

#[test]
fn multisegment_pointers_and_validity() {
    let packet = Packet::parse(FAR, 100.0).unwrap();
    let frame = Reader::default().classify(Some(&packet), 100.02);
    assert_eq!(frame.speed, Some(86.4));
    assert!(frame.pv5);
    assert_eq!(frame.alert.unwrap().status, 2);
    for bytes in [
        include_bytes!("fixtures/wrong-event.packet").as_slice(),
        include_bytes!("fixtures/wrong-stamp.packet").as_slice(),
        include_bytes!("fixtures/invalid.packet").as_slice(),
    ] {
        let packet = Packet::parse(bytes, 100.0).unwrap();
        let frame = Reader::default().classify(Some(&packet), 100.02);
        assert!(frame.speed.is_none());
        assert_eq!(frame.bsd, [false, false]);
    }
    let packet = Packet::parse(include_bytes!("fixtures/notcar.packet"), 100.0).unwrap();
    let frame = Reader::default().classify(Some(&packet), 100.02);
    assert!(!frame.pv5 && !frame.dashboard_supported);
}

#[test]
fn reverse_and_stale_data_have_no_model_projection() {
    for bytes in [REVERSE, OLD] {
        let packet = Packet::parse(bytes, 100.0).unwrap();
        let frame = Reader::default().classify(Some(&packet), 100.15);
        assert!(frame.path.is_empty());
        if bytes == REVERSE {
            assert_eq!(frame.gear, Some("R"));
        } else {
            assert!(frame.gear.is_none());
        }
    }
}

#[test]
fn blank_critical_survives_and_nonfinite_or_overlength_input_is_rejected() {
    let packet = Packet::parse(BLANK, 100.0).unwrap();
    let frame = Reader::default().classify(Some(&packet), 100.01);
    assert_eq!(frame.alert.unwrap().status, 2);
    assert!(Packet::parse(CLEAR, 99.999).is_none());
    assert!(Packet::parse(CLEAR, 100.5).is_none());
    assert!(Packet::parse(CLEAR, f64::NAN).is_none());
    assert!(Packet::parse(&vec![0; 512 * 1024 + 9], 100.0).is_none());
    assert!(Packet::parse(&CLEAR[..250], 100.0).is_none());
}

#[test]
fn camera_is_explicit_replay_only_and_critical_or_reverse_remove_the_image() {
    let road = Packet::parse(include_bytes!("fixtures/camera-road.packet"), 100.0).unwrap();
    let mut reader = Reader::with_camera_preview();
    let default = Reader::default().classify(Some(&road), 100.01);
    assert!(!default.dashboard_supported && !default.preview_dashboard && default.camera.is_none());
    let preview = reader.classify(Some(&road), 100.01);
    assert!(preview.preview_dashboard && !preview.dashboard_supported);
    let image = preview.camera.unwrap();
    assert_eq!(image.stream, jet_display::CameraStream::Road);
    assert_eq!(image.frame_id, 775);
    assert_eq!((image.source_width, image.source_height), (1928, 1208));
    assert_eq!(image.zoom_factor, 1.0);
    for bytes in [
        include_bytes!("fixtures/camera-critical.packet").as_slice(),
        include_bytes!("fixtures/camera-reverse.packet").as_slice(),
        include_bytes!("fixtures/camera-stale.packet").as_slice(),
        include_bytes!("fixtures/camera-invalid.packet").as_slice(),
    ] {
        let packet = Packet::parse(bytes, 100.0).unwrap();
        assert!(reader.classify(Some(&packet), 100.01).camera.is_none());
    }
    let repeated = Packet::parse(include_bytes!("fixtures/camera-repeat.packet"), 100.28).unwrap();
    assert!(reader.classify(Some(&repeated), 100.3).camera.is_none());
}

#[test]
fn camera_auto_preserves_36_56_kph_hysteresis() {
    use jet_display::CameraStream::{Road, Wide};
    let middle =
        Packet::parse(include_bytes!("fixtures/camera-auto-middle.packet"), 100.0).unwrap();
    let low = Packet::parse(include_bytes!("fixtures/camera-auto-low.packet"), 100.0).unwrap();
    let high = Packet::parse(include_bytes!("fixtures/camera-auto-high.packet"), 100.0).unwrap();
    let fixed = Packet::parse(include_bytes!("fixtures/camera-wide.packet"), 100.0).unwrap();
    let mut reader = Reader::with_camera_preview();
    for (packet, expected) in [
        (&middle, Road),
        (&low, Wide),
        (&middle, Wide),
        (&high, Road),
        (&fixed, Wide),
    ] {
        let preview = reader.classify(Some(packet), 100.05).camera.unwrap();
        assert_eq!(preview.stream, expected);
    }
}
