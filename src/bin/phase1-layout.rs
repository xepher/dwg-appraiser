use anyhow::{Context, Result, ensure};
use image::{DynamicImage, GenericImageView, imageops::FilterType};
use rstar::{
    AABB, RTree,
    primitives::{GeomWithData, Rectangle},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::fs::File;
use std::io::{BufReader, stdout};
use std::path::{Component, Path};

const TEXT_KINDS: [&str; 4] = ["TEXT", "MTEXT", "ATTRIB", "ATTDEF"];
type Point = [f64; 2];
type Affine = [f64; 6];
type SpatialIndex = RTree<GeomWithData<Rectangle<Point>, usize>>;

#[derive(Clone, Copy, Deserialize, Serialize)]
struct Bounds([f64; 4]);

impl Bounds {
    fn width(self) -> f64 {
        self.0[2] - self.0[0]
    }
    fn height(self) -> f64 {
        self.0[3] - self.0[1]
    }
    fn area(self) -> f64 {
        self.width() * self.height()
    }
    fn valid(self) -> bool {
        self.0.iter().all(|v| v.is_finite()) && self.width() >= 0.0 && self.height() >= 0.0
    }
    fn envelope(self) -> AABB<Point> {
        let [x0, y0, x1, y1] = self.0;
        AABB::from_corners([x0, y0], [x1, y1])
    }
    fn center(self) -> Point {
        [
            self.0[0] + self.width() / 2.0,
            self.0[1] + self.height() / 2.0,
        ]
    }
    fn expand(self, gap: f64) -> Self {
        let [x0, y0, x1, y1] = self.0;
        Self([x0 - gap, y0 - gap, x1 + gap, y1 + gap])
    }
    fn union(self, other: Self) -> Self {
        let [x0, y0, x1, y1] = self.0;
        let [a0, b0, a1, b1] = other.0;
        Self([x0.min(a0), y0.min(b0), x1.max(a1), y1.max(b1)])
    }
    fn contains(self, other: Self) -> bool {
        let [x0, y0, x1, y1] = self.0;
        let [a0, b0, a1, b1] = other.0;
        a0 >= x0 && b0 >= y0 && a1 <= x1 && b1 <= y1
    }
}

#[derive(Deserialize)]
struct Entity {
    kind: String,
    layer: String,
    root_handle: Option<String>,
    viewport: Option<String>,
    bounds: Bounds,
    segments: Vec<[Point; 2]>,
    closed: bool,
    text: Option<String>,
    text_height: Option<f64>,
}

impl Entity {
    fn is_text(&self) -> bool {
        TEXT_KINDS.contains(&self.kind.as_str())
    }
}

#[derive(Deserialize, Serialize)]
struct Viewport {
    handle: String,
    bounds: Bounds,
    scale: f64,
    rotation_deg: f64,
    model_to_layout: Affine,
    rectangular_clip: bool,
}

#[derive(Deserialize, Serialize)]
struct Render {
    width: u32,
    height: u32,
    bounds: Bounds,
    target_dpi: u16,
}

#[derive(Deserialize)]
struct Sheet {
    name: String,
    slug: String,
    png: String,
    render: Render,
    paper_mm: Option<Point>,
    entities: Vec<Entity>,
    viewports: Vec<Viewport>,
    attributes: Value,
    flags: Vec<String>,
}

#[derive(Serialize)]
struct Slice {
    level: &'static str,
    file: String,
    width: u32,
    height: u32,
    crop_px: [u32; 4],
    px_to_layout: Affine,
    viewport: Option<String>,
    viewport_bounds: Option<Bounds>,
    layout_to_model: Option<Affine>,
}

fn inverse(a: Affine) -> Option<Affine> {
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

fn interior_intersection(bounds: Bounds, [from, to]: [Point; 2]) -> bool {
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

fn frame_index(sheet: &Sheet) -> Option<usize> {
    let canvas = sheet.render.bounds.area();
    sheet
        .entities
        .iter()
        .enumerate()
        .filter(|(_, e)| {
            if !e.closed || e.bounds.area() < canvas * 0.40 || e.segments.len() < 4 {
                return false;
            }
            let [x0, y0, x1, y1] = e.bounds.0;
            let tolerance = e.bounds.width().max(e.bounds.height()) * 1e-5;
            e.segments.iter().all(|[a, b]| {
                [x0, x1]
                    .iter()
                    .any(|x| (a[0] - x).abs() <= tolerance && (b[0] - x).abs() <= tolerance)
                    || [y0, y1]
                        .iter()
                        .any(|y| (a[1] - y).abs() <= tolerance && (b[1] - y).abs() <= tolerance)
            })
        })
        .max_by(|(_, a), (_, b)| a.bounds.area().total_cmp(&b.bounds.area()))
        .map(|(i, _)| i)
}

fn spatial_index(entities: &[Entity], exclude: Option<usize>) -> SpatialIndex {
    RTree::bulk_load(
        entities
            .iter()
            .enumerate()
            .filter(|(index, e)| Some(*index) != exclude && !e.is_text() && !e.segments.is_empty())
            .map(|(index, e)| GeomWithData::new(Rectangle::from_aabb(e.bounds.envelope()), index))
            .collect(),
    )
}

fn text_overlaps(entities: &[Entity], index: &SpatialIndex) -> Vec<usize> {
    entities
        .iter()
        .enumerate()
        .filter_map(|(i, text)| {
            if !text.is_text() {
                return None;
            }
            let hit = index
                .locate_in_envelope_intersecting(&text.bounds.envelope())
                .any(|entry| {
                    let other = &entities[entry.data];
                    let same_root = text.root_handle.as_ref().is_some_and(|id| !id.is_empty())
                        && text.root_handle == other.root_handle
                        && text.viewport == other.viewport;
                    !same_root
                        && other
                            .segments
                            .iter()
                            .any(|s| interior_intersection(text.bounds, *s))
                });
            hit.then_some(i)
        })
        .collect()
}

fn clusters(entities: &[Entity], index: &SpatialIndex, gap: f64) -> Vec<Bounds> {
    let mut groups = Vec::new();
    let mut seen = vec![false; entities.len()];
    for item in index.iter() {
        if seen[item.data] {
            continue;
        }
        seen[item.data] = true;
        let mut stack = vec![item.data];
        let mut region = entities[item.data].bounds;
        let mut count = 0;
        while let Some(i) = stack.pop() {
            count += 1;
            let bounds = entities[i].bounds;
            region = region.union(bounds);
            for next in index.locate_in_envelope_intersecting(&bounds.expand(gap).envelope()) {
                if !seen[next.data] {
                    seen[next.data] = true;
                    stack.push(next.data);
                }
            }
        }
        groups.push((count, region));
    }
    groups.sort_by(|a, b| b.0.cmp(&a.0));
    groups
        .into_iter()
        .take(8)
        .map(|(_, r)| r.expand(gap))
        .collect()
}

fn crop_rect(image: &DynamicImage, canvas: Bounds, area: Bounds) -> Option<[u32; 4]> {
    let (w, h) = (f64::from(image.width()), f64::from(image.height()));
    let x = |v| (v - canvas.0[0]) / canvas.width() * w;
    let y = |v| (canvas.0[3] - v) / canvas.height() * h;
    let [x0, y0, x1, y1] = area.0;
    let left = x(x0).floor().clamp(0.0, w) as u32;
    let right = x(x1).ceil().clamp(0.0, w) as u32;
    let top = y(y1).floor().clamp(0.0, h) as u32;
    let bottom = y(y0).ceil().clamp(0.0, h) as u32;
    (right > left && bottom > top).then(|| [left, top, right - left, bottom - top])
}

fn slice_affine(canvas: Bounds, raster: (u32, u32), crop: [u32; 4], output: (u32, u32)) -> Affine {
    let [left, top, w, h] = crop.map(f64::from);
    let dx = canvas.width() / f64::from(raster.0);
    let dy = canvas.height() / f64::from(raster.1);
    [
        dx * w / f64::from(output.0),
        0.0,
        canvas.0[0] + dx * left,
        0.0,
        -dy * h / f64::from(output.1),
        canvas.0[3] - dy * top,
    ]
}

fn emit_slice(
    image: &DynamicImage,
    sheet: &Sheet,
    output: &Path,
    level: &'static str,
    index: usize,
    area: Bounds,
    viewport: Option<&Viewport>,
) -> Result<Option<Slice>> {
    let canvas = sheet.render.bounds;
    let Some(crop_px @ [left, top, w, h]) = crop_rect(image, canvas, area) else {
        return Ok(None);
    };
    let input = image.crop_imm(left, top, w, h);
    let output_image = if w.max(h) > 1_536 {
        input.resize(1_536, 1_536, FilterType::Triangle)
    } else {
        input
    };
    let (width, height) = output_image.dimensions();
    let affine = slice_affine(canvas, image.dimensions(), crop_px, (width, height));
    let file = format!("{}-{level}-{index:02}.png", sheet.slug);
    output_image.save(output.join(&file))?;
    Ok(Some(Slice {
        level,
        file,
        width,
        height,
        crop_px,
        px_to_layout: affine,
        viewport: viewport.map(|v| v.handle.clone()),
        viewport_bounds: viewport.map(|v| v.bounds),
        layout_to_model: viewport
            .filter(|v| v.rectangular_clip)
            .and_then(|v| inverse(v.model_to_layout)),
    }))
}

fn blank_fraction(image: &DynamicImage, canvas: Bounds, area: Bounds) -> Option<f64> {
    let [x, y, w, h] = crop_rect(image, canvas, area)?;
    let luma = image.crop_imm(x, y, w, h).to_luma8();
    let light = luma.as_raw().iter().filter(|&&v| v >= 245).count();
    Some(light as f64 / (f64::from(w) * f64::from(h)))
}

fn metrics(sheet: &Sheet, image: &DynamicImage, frame: Option<usize>, overlaps: &[usize]) -> Value {
    let frame_bounds = frame.map(|i| sheet.entities[i].bounds);
    let canvas = sheet.render.bounds;
    let mut layers = BTreeMap::<&str, usize>::new();
    let mut heights = Vec::new();
    for entity in &sheet.entities {
        *layers.entry(&entity.layer).or_default() += 1;
        if let Some(height) = entity.text_height.filter(|h| h.is_finite() && *h > 0.0) {
            heights.push(height);
        }
    }
    heights.sort_by(f64::total_cmp);
    let median = (!heights.is_empty())
        .then(|| (heights[(heights.len() - 1) / 2] + heights[heights.len() / 2]) / 2.0);
    let visible_area = frame_bounds.unwrap_or(canvas);
    let title_texts: Vec<&str> = sheet
        .entities
        .iter()
        .filter_map(|e| {
            let [x, y] = e.bounds.center();
            (x >= visible_area.0[0] + 0.60 * visible_area.width()
                && y <= visible_area.0[1] + 0.25 * visible_area.height())
            .then_some(e.text.as_deref())
            .flatten()
        })
        .collect();
    let outside = frame_bounds.map(|border| {
        let border = border.expand(border.width().max(border.height()) * 1e-5);
        sheet
            .entities
            .iter()
            .filter(|e| !border.contains(e.bounds))
            .count()
    });
    let relative_height = median
        .zip(frame_bounds)
        .and_then(|(height, frame)| (frame.height() > 0.0).then(|| height / frame.height()));
    json!({
        "frame_bounds": frame_bounds, "paper_mm": sheet.paper_mm, "layers": layers, "layer_count": layers.len(),
        "entity_count": sheet.entities.len(), "text_count": heights.len(),
        "text_height_median": median, "text_height_to_frame_height": relative_height,
        "text_line_overlap_count": overlaps.len(), "out_of_frame_count": outside,
        "blank_fraction": blank_fraction(image, canvas, visible_area), "blank_fraction_area": if frame.is_some() { "frame" } else { "render" },
        "title_candidate_texts": title_texts, "title_candidate_count": title_texts.len(), "block_attributes": sheet.attributes,
        "viewport_scales": sheet.viewports.iter().map(|v| v.scale).collect::<Vec<_>>()
    })
}

fn process(sheet: Sheet, output: &Path) -> Result<Value> {
    ensure!(
        sheet.slug.starts_with("sheet-") && sheet.slug[6..].bytes().all(|b| b.is_ascii_digit()),
        "invalid sheet slug"
    );
    let mut components = Path::new(&sheet.png).components();
    ensure!(
        matches!(components.next(), Some(Component::Normal(_))) && components.next().is_none(),
        "invalid sheet image name"
    );
    let canvas = sheet.render.bounds;
    ensure!(
        canvas.valid()
            && canvas.area().is_finite()
            && canvas.area() > 0.0
            && sheet.entities.iter().all(|e| e.bounds.valid()),
        "invalid sheet extents"
    );
    let image = image::open(output.join(&sheet.png))?;
    ensure!(
        image.dimensions() == (sheet.render.width, sheet.render.height),
        "sheet raster dimensions differ from manifest"
    );
    let frame = frame_index(&sheet);
    let index = spatial_index(&sheet.entities, frame);
    let overlaps = text_overlaps(&sheet.entities, &index);
    let gap = canvas.width().max(canvas.height()) * 0.015;
    let mut slices = Vec::new();
    slices.extend(emit_slice(
        &image, &sheet, output, "whole", 1, canvas, None,
    )?);
    if sheet.viewports.is_empty() {
        let regions = clusters(&sheet.entities, &index, gap);
        for (i, bounds) in regions.into_iter().enumerate() {
            slices.extend(emit_slice(
                &image,
                &sheet,
                output,
                "view",
                i + 1,
                bounds,
                None,
            )?);
        }
    } else {
        for (i, view) in sheet.viewports.iter().enumerate() {
            ensure!(view.bounds.valid(), "invalid viewport bounds");
            slices.extend(emit_slice(
                &image,
                &sheet,
                output,
                "view",
                i + 1,
                view.bounds,
                Some(view),
            )?);
        }
    }
    let center = overlaps.first().map_or_else(
        || {
            index
                .iter()
                .max_by_key(|e| {
                    index
                        .locate_in_envelope_intersecting(
                            &sheet.entities[e.data].bounds.expand(gap).envelope(),
                        )
                        .count()
                })
                .map_or_else(
                    || canvas.center(),
                    |e| sheet.entities[e.data].bounds.center(),
                )
        },
        |&i| sheet.entities[i].bounds.center(),
    );
    let [x, y] = center;
    let (dx, dy) = (canvas.width() * 0.10, canvas.height() * 0.10);
    let detail = Bounds([x - dx, y - dy, x + dx, y + dy]);
    let view = sheet.viewports.iter().find(|v| v.bounds.contains(detail));
    slices.extend(emit_slice(
        &image, &sheet, output, "detail", 1, detail, view,
    )?);
    Ok(
        json!({"layout": sheet.name, "render": sheet.render, "viewports": sheet.viewports, "flags": sheet.flags,
              "metrics": metrics(&sheet, &image, frame, &overlaps), "slices": slices}),
    )
}

fn main() -> Result<()> {
    let mut args = std::env::args_os().skip(1);
    let manifest = args
        .next()
        .context("usage: phase1-layout <sheet.json> <output-dir>")?;
    let output = args.next().context("missing output directory")?;
    let sheet = serde_json::from_reader(BufReader::new(File::open(manifest)?))?;
    serde_json::to_writer(stdout().lock(), &process(sheet, Path::new(&output))?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn crossing_segments_must_enter_text_interior() {
        let box_ = Bounds([0.0, 0.0, 10.0, 10.0]);
        assert!(interior_intersection(box_, [[-1.0, 5.0], [11.0, 5.0]]));
        assert!(!interior_intersection(box_, [[-1.0, 0.0], [11.0, 0.0]]));
        assert!(!interior_intersection(box_, [[-1.0, 0.0], [1.0, -1.0]]));
    }

    #[test]
    fn crop_clips_pixels_and_flips_vertical_coordinates() {
        let image = DynamicImage::new_luma8(1000, 500);
        let canvas = Bounds([0.0, 0.0, 100.0, 100.0]);
        let inside = Bounds([10.0, 20.0, 60.0, 80.0]);
        assert_eq!(
            crop_rect(&image, canvas, inside),
            Some([100, 100, 500, 300])
        );
        let clipped = Bounds([-10.0, -4.0, 50.0, 80.0]);
        assert_eq!(crop_rect(&image, canvas, clipped), Some([0, 100, 500, 400]));
        let outside = Bounds([101.0, 1.0, 120.0, 25.0]);
        assert_eq!(crop_rect(&image, canvas, outside), None);
    }

    #[test]
    fn resized_slice_pixel_maps_back_to_model_anchor() {
        let canvas = Bounds([0.0, 0.0, 100.0, 100.0]);
        let slice = slice_affine(canvas, (1000, 500), [100, 200, 300, 200], (150, 100));
        let layout_x = slice[0] * 30.0 + slice[2];
        let layout_y = slice[4] * 25.0 + slice[5];
        assert_eq!([layout_x, layout_y], [16.0, 50.0]);
        let model = inverse([0.0, -2.0, 30.0, 2.0, 0.0, 40.0]).unwrap();
        assert_eq!(model[0] * layout_x + model[1] * layout_y + model[2], 5.0);
        assert_eq!(model[3] * layout_x + model[4] * layout_y + model[5], 7.0);
    }

    #[test]
    fn inverse_restores_rotated_scaled_coordinates() {
        let inverse = inverse([0.0, -2.0, 30.0, 2.0, 0.0, 40.0]).unwrap();
        assert_eq!(inverse[0] * 16.0 + inverse[1] * 50.0 + inverse[2], 5.0);
        assert_eq!(inverse[3] * 16.0 + inverse[4] * 50.0 + inverse[5], 7.0);
    }
}
