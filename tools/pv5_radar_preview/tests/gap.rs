use pv5_radar_preview::gap::{slew, Gap};
const G: Gap = Gap {
    follow_s: 1.56,
    stop_m: 4.5,
};

#[test]
fn arrival_is_at_matched_speed_not_current_ego_speed() {
    assert!((G.target(28., 4.).unwrap() - 41.94).abs() < 1e-9);
    assert_eq!(G.target(28., 4.), G.target(24., 0.));
    assert_eq!(G.limit(G.target(24., 0.).unwrap(), 0., 24.), Some(0.));
}
#[test]
fn closing_distance_and_driver_setting_change_the_limit() {
    let a = G.limit(130., 4., 28.).unwrap();
    assert!(G.limit(100., 4., 28.).unwrap() < a);
    assert!(G.limit(130., 6., 28.).unwrap() < a);
    assert!(Gap { follow_s: 2., ..G }.limit(130., 4., 28.).unwrap() < a);
    assert!(Gap { stop_m: 7., ..G }.limit(130., 4., 28.).unwrap() < a);
    assert!(G.limit(130., 0., 28.).unwrap() > 0.);
}
#[test]
fn velocity_matching_and_smooth_terminal_join() {
    let d = G.target(25., 1.).unwrap() + 3.;
    let center = G.limit(d, 1., 25.).unwrap();
    assert!((center + 1. / 3.).abs() < 1e-9);
    for step in [-0.00001, 0.00001] {
        let change = G.limit(d + step, 1., 25.).unwrap() - center;
        assert!((change / step - 1. / 9.).abs() < 1e-5);
    }
    for u in [0.0001, 0.01, 0.1, 0.5, 1.] {
        let a = G.limit(d - 3. + 3. * u, u, 24. + u).unwrap();
        assert!((a + u / 3.).abs() < 1e-10);
    }
}
#[test]
fn rejects_missing_and_invalid_settings() {
    for f in [0., -1., f64::NAN, f64::INFINITY, 10.01] {
        assert!(Gap { follow_s: f, ..G }.limit(100., 3., 20.).is_none());
        assert!(Gap { stop_m: f, ..G }.limit(100., 3., 20.).is_none());
    }
    for f in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
        assert!(G.limit(f, 4., 25.).is_none());
        assert!(G.limit(80., f, 25.).is_none());
        assert!(G.limit(80., 4., f).is_none());
    }
    assert!(G.limit(80., 25., 25.).is_none());
    assert!(G.limit(80., 2., 9.).is_none());
}
#[test]
fn constant_lead_closed_loop() {
    // Ideal 20 Hz sampling, zero sensor noise. Drive only the scalar profile.
    for gap in [1.10, 1.30, 1.60, 1.80] {
        for (mut d, mut u, lead) in [(148.4, 3.86, 24.17), (90., 5., 20.), (190., 7., 21.)] {
            let g = Gap { follow_s: gap, ..G };
            let target = g.target(lead, 0.).unwrap();
            let mut prev = 0.2;
            for _ in 0..2400 {
                let a = slew(g.limit(d, u, lead + u).unwrap(), prev, 0.05).min(0.2);
                assert!((a - prev).abs() <= 0.050001 && a >= -0.5);
                d -= 0.05 * (u + 0.025 * a);
                u += 0.05 * a;
                prev = a;
                assert!(d + 0.01 >= target);
            }
            assert!((d - target).abs() < 0.01 && u.abs() < 0.01 && prev.abs() < 0.01);
        }
    }
}
#[test]
fn braking_budget_is_not_a_distance_guarantee() {
    let target = G.target(30., 10.).unwrap();
    assert!(120. - target < 10. * 10. / (2. * 0.5));
    assert_eq!(G.limit(120., 10., 30.), Some(-0.5));
    assert_eq!(slew(-0.5, 0., 0.1), -0.05);
    assert_eq!(slew(-0.5, 0., 0.025), -0.025);
    assert_eq!(slew(0., -0.5, 0.05), -0.45);
}
