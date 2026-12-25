// Letting a model aim. Measured on Bonsai 27B (11 targets, evidence/film/aim-test3.json): pixel boxes covered a target at
// least half in 0 of 11 (it answers in 0-1000 even when told pixels); an 8×5 labelled grid with half a cell of padding
// covered 11 of 11 whole. Asked whether a crop shows a thing it said yes on a miss 0 of 11 times, so a label makes a miss
// visible; in a film session it wrote "Hands/pen are clean" from a crop of a water bottle. Same contract as Core's read.
import {VisualError} from './core/contracts.js';

const CELLS_ON_LONG_SIDE = 8;

/** Letters run left to right and numbers top to bottom; the long side has eight cells. */
export function gridOf(width, height) {
  const short = Math.max(2, Math.round(CELLS_ON_LONG_SIDE * Math.min(width, height) / Math.max(width, height)));
  return width >= height ? {columns: CELLS_ON_LONG_SIDE, rows: short} : {columns: short, rows: CELLS_ON_LONG_SIDE};
}

const lastCell = ({columns, rows}) => `${String.fromCharCode(64 + columns)}${rows}`;

export function validCell(cell) {
  return typeof cell === 'string' && /^[A-Za-z][1-9]\d?(:[A-Za-z][1-9]\d?)?$/.test(cell.trim());
}

/** A cell or block, padded by half a cell on each side and clipped to the picture. `grid` is the one the model was shown. */
export function cellRegion(cell, width, height, grid = gridOf(width, height), {whole = true} = {}) {
  const refuse = () => new VisualError('INVALID_CELL', `${JSON.stringify(cell)} is not a cell of this picture: use A1 to ${lastCell(grid)}, or a block like C2:D3`, 'recoverable', grid);
  if (!validCell(cell)) throw refuse();
  const [first, second = first] = cell.trim().toUpperCase().split(':');
  const column = (name) => name.charCodeAt(0) - 65, row = (name) => Number(name.slice(1)) - 1;
  const left = Math.min(column(first), column(second)), right = Math.max(column(first), column(second));
  const top = Math.min(row(first), row(second)), bottom = Math.max(row(first), row(second));
  if (right >= grid.columns || bottom >= grid.rows) throw refuse();
  const cellWidth = width / grid.columns, cellHeight = height / grid.rows;
  const low = whole ? Math.floor : (n) => n, high = whole ? Math.ceil : (n) => n;
  const x = Math.max(0, low((left - 0.5) * cellWidth)), y = Math.max(0, low((top - 0.5) * cellHeight));
  return {x, y, width: Math.min(width, high((right + 1.5) * cellWidth)) - x, height: Math.min(height, high((bottom + 1.5) * cellHeight)) - y};
}

/** Whether a region names its place on the picture as it is seen (a cell, or an area in thousandths), not in pixels. */
export const placed = (region) => region?.cell !== undefined || region?.area !== undefined;

// A model reads a place off a picture in thousandths of it, whatever its size, 0.1 to 1.3 % off (measured 2026-12-23): the
// crop is a little wider than what was named, as Core's read makes it.
const SLACK = 15;
function areaRegion(area, width, height) {
  const [left, top, right, bottom] = area.map((v, i) => Math.min(1000, Math.max(0, v + (i < 2 ? -SLACK : SLACK))) / 1000);
  const x = Math.floor(left * width), y = Math.floor(top * height);
  return {x, y, width: Math.ceil(right * width) - x, height: Math.ceil(bottom * height) - y};
}

/** The cell and label parts of a region as given, checked; null when it has neither, and then it is what it always was. */
export function aimOf(region, name = 'region') {
  if (!placed(region) && region?.label === undefined) return null;
  if (region.area !== undefined && (region.cell !== undefined || ['x', 'y', 'width', 'height'].some((key) => region[key] !== undefined))) throw new VisualError('INVALID_INPUT', `A ${name} is an area, a cell or x,y,width,height, one of them`, 'recoverable');
  if (region.area !== undefined && (!Array.isArray(region.area) || region.area.length !== 4 || !region.area.every((v) => Number.isFinite(v) && v >= 0 && v <= 1000) || region.area[0] >= region.area[2] || region.area[1] >= region.area[3])) throw new VisualError('INVALID_INPUT', `A ${name} area is [left, top, right, bottom], each 0-1000 across or down the picture, with left < right and top < bottom`, 'recoverable');
  if (region.cell !== undefined && ['x', 'y', 'width', 'height'].some((key) => region[key] !== undefined)) throw new VisualError('INVALID_INPUT', `A ${name} is a cell or x,y,width,height, not both`, 'recoverable');
  if (region.cell !== undefined && !validCell(region.cell)) throw new VisualError('INVALID_CELL', `${JSON.stringify(region.cell)} is not a cell: use a letter and a number like F3, or a block like E2:F3`, 'recoverable');
  if (region.label !== undefined && (typeof region.label !== 'string' || !region.label.trim() || region.label.length > 200)) throw new VisualError('INVALID_INPUT', `A ${name} label says what you want to see, in at most 200 characters`, 'recoverable');
  return {...(region.area === undefined ? {} : {area: region.area}), ...(region.cell === undefined ? {} : {cell: region.cell}), ...(region.label === undefined ? {} : {label: region.label})};
}

/** {region, aim}: the rectangle to crop and what was aimed at. A region with neither field passes through untouched. */
export function aimedRegion(region, width, height, {grid, whole = true, name} = {}) {
  const aim = aimOf(region, name);
  if (!aim) return {region, aim: null};
  if (aim.area !== undefined) return {region: areaRegion(aim.area, width, height), aim};
  if (aim.cell !== undefined) return {region: cellRegion(aim.cell, width, height, grid, {whole}), aim};
  return {region: {x: region.x, y: region.y, width: region.width, height: region.height}, aim};
}

export const aimNote = (aim) => `Check that this view shows ${aim?.label === undefined ? 'what you aimed at' : JSON.stringify(aim.label)}; if it does not, aim again with another area or cell.`;
export const gridNote = (grid, route) => `Cells A1 to ${lastCell(grid)} cover the whole picture, letters left to right, numbers top to bottom, each labelled at its top-left. Ask for a closer view with ${route} {cell:"C2"} or a block {cell:"C2:D3"} and a label saying what you want to see; half a cell of padding is added. The yellow grid is drawn on this view: it is not in the picture.`;
export const LOCATOR_NOTE = 'Red numbered boxes on the overview mark where each crop came from: they are not in the picture.';
const edges = {x: {type: 'number'}, y: {type: 'number'}, width: {type: 'number'}, height: {type: 'number'}};
/** The schema of a region a model aims: a rectangle in the tool's own space, or a grid cell, with an optional label. */
export const aimedSchema = (description, extra = {}) => ({type: 'object', additionalProperties: false, properties: {...edges, ...extra,
  area: {type: 'array', items: {type: 'number', minimum: 0, maximum: 1000}, minItems: 4, maxItems: 4, description: 'The plain way: [left, top, right, bottom], each 0-1000 across or down the picture as you see it.'},
  cell: {type: 'string', description: 'A grid cell like F3 or a block like E2:F3, as labelled on a grid:true view; half a cell of padding is added.'},
  label: {type: 'string', description: 'What you want to see there; echoed so you can check the view shows it.'}},
  anyOf: [{required: ['x', 'y', 'width', 'height']}, {required: ['cell']}, {required: ['area']}], ...(description ? {description} : {})});
