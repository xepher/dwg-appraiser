use rstar::AABB;
use serde::{Deserialize, Serialize};

pub type Point = [f64; 2];
pub type Segment = [Point; 2];
pub type Affine = [f64; 6];

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Serialize)]
#[serde(transparent)]
pub struct Bounds(pub [f64; 4]);

impl Bounds {
    pub fn width(self) -> f64 {
        self.0[2] - self.0[0]
    }
    pub fn height(self) -> f64 {
        self.0[3] - self.0[1]
    }
    pub fn area(self) -> f64 {
        self.width() * self.height()
    }
    pub fn valid(self) -> bool {
        self.0.iter().all(|v| v.is_finite()) && self.width() >= 0.0 && self.height() >= 0.0
    }
    pub fn envelope(self) -> AABB<Point> {
        let [x0, y0, x1, y1] = self.0;
        AABB::from_corners([x0, y0], [x1, y1])
    }
    pub fn center(self) -> Point {
        [
            self.0[0] + self.width() / 2.0,
            self.0[1] + self.height() / 2.0,
        ]
    }
    pub fn expand(self, gap: f64) -> Self {
        let [x0, y0, x1, y1] = self.0;
        Self([x0 - gap, y0 - gap, x1 + gap, y1 + gap])
    }
    pub fn union(self, other: Self) -> Self {
        let [x0, y0, x1, y1] = self.0;
        let [a0, b0, a1, b1] = other.0;
        Self([x0.min(a0), y0.min(b0), x1.max(a1), y1.max(b1)])
    }
    pub fn contains(self, other: Self) -> bool {
        let [x0, y0, x1, y1] = self.0;
        let [a0, b0, a1, b1] = other.0;
        a0 >= x0 && b0 >= y0 && a1 <= x1 && b1 <= y1
    }
    pub fn intersection(self, other: Self) -> Option<Self> {
        let [x0, y0, x1, y1] = self.0;
        let [a0, b0, a1, b1] = other.0;
        let clipped = Self([x0.max(a0), y0.max(b0), x1.min(a1), y1.min(b1)]);
        clipped.valid().then_some(clipped)
    }
    pub fn project(self, transform: Affine) -> Option<Self> {
        let [x0, y0, x1, y1] = self.0;
        let [a, b, c, d, e, f] = transform;
        let points = [[x0, y0], [x0, y1], [x1, y0], [x1, y1]]
            .map(|[x, y]| [a * x + b * y + c, d * x + e * y + f]);
        if !points.iter().flatten().all(|v| v.is_finite()) {
            return None;
        }
        points
            .into_iter()
            .map(|[x, y]| Self([x, y, x, y]))
            .reduce(Self::union)
    }
}

pub fn inverse(a: Affine) -> Option<Affine> {
    let [xx, xy, tx, yx, yy, ty] = a;
    let d = xx * yy - xy * yx;
    if !d.is_finite() || d == 0.0 {
        return None;
    }
    let result = [
        yy / d,
        -xy / d,
        (xy * ty - yy * tx) / d,
        -yx / d,
        xx / d,
        (yx * tx - xx * ty) / d,
    ];
    result.iter().all(|x| x.is_finite()).then_some(result)
}

pub fn interior_intersection(bounds: Bounds, [from, to]: Segment) -> bool {
    let width = bounds.width().min(bounds.height());
    if width <= 0.0 {
        return false;
    }
    let interior = bounds.expand(-width * 1e-6).0;
    let (mut start, mut end) = (0.0_f64, 1.0_f64);
    for axis in 0..2 {
        let delta = to[axis] - from[axis];
        if delta == 0.0 {
            if !(interior[axis]..=interior[axis + 2]).contains(&from[axis]) {
                return false;
            }
            continue;
        }
        let low = (interior[axis] - from[axis]) / delta;
        let high = (interior[axis + 2] - from[axis]) / delta;
        start = start.max(low.min(high));
        end = end.min(low.max(high));
    }
    start <= end
}

pub fn segment_bounds([a, b]: Segment) -> Bounds {
    Bounds([
        a[0].min(b[0]),
        a[1].min(b[1]),
        a[0].max(b[0]),
        a[1].max(b[1]),
    ])
}

pub fn proper_crossing([p, end]: Segment, [q, other]: Segment) -> Option<Point> {
    let sub = |a: Point, b: Point| [a[0] - b[0], a[1] - b[1]];
    let cross = |a: Point, b: Point| a[0] * b[1] - a[1] * b[0];
    let r = sub(end, p);
    let s = sub(other, q);
    let delta = sub(q, p);
    let denominator = cross(r, s);
    let t = cross(delta, s) / denominator;
    let u = cross(delta, r) / denominator;
    let internal = |x: f64| x > 1e-8 && x < 1.0 - 1e-8;
    (internal(t) && internal(u)).then_some([p[0] + t * r[0], p[1] + t * r[1]])
}
