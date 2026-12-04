/*
 * The bundled MP4 encoder marks predicted frames as sync samples. Its muxer
 * omits stss when all samples are marked sync, which tells editors that any
 * frame can be decoded independently. Rebuild stss from the actual AVC IDRs.
 */
async function repairMp4Keyframes(blob) {
  const data = new DataView(await blob.arrayBuffer());
  const check = (condition, reason) => {
    if (!condition) throw new Error(`Cannot index MP4 keyframes: ${reason}`);
  };
  const type = at => String.fromCharCode(
    data.getUint8(at), data.getUint8(at + 1), data.getUint8(at + 2), data.getUint8(at + 3)
  );

  function boxes(start, end) {
    const result = [];
    for (let at = start; at < end;) {
      check(at + 8 <= end, 'truncated box header');
      const declaredSize = data.getUint32(at);
      const header = declaredSize === 1 ? 16 : 8;
      check(at + header <= end, 'truncated extended box header');
      const size = declaredSize === 1 ? Number(data.getBigUint64(at + 8))
        : declaredSize || end - at;
      check(Number.isSafeInteger(size) && size >= header && size <= end - at,
        'invalid box size');
      result.push({start: at, data: at + header, end: at + size,
        type: type(at + 4), standardSize: header === 8 && declaredSize !== 0});
      at += size;
    }
    return result;
  }

  function one(entries, name) {
    const matches = entries.filter(entry => entry.type === name);
    check(matches.length === 1, `expected one ${name} box`);
    return matches[0];
  }

  function table(atom, stride) {
    check(atom.data + 8 <= atom.end, `truncated ${atom.type} table`);
    const count = data.getUint32(atom.data + 4);
    const start = atom.data + 8;
    check(count * stride === atom.end - start, `invalid ${atom.type} entry count`);
    return {count, start};
  }

  const top = boxes(0, data.byteLength);
  const movie = one(top, 'moov');
  const tracks = boxes(movie.data, movie.end).filter(entry => entry.type === 'trak');
  let video;
  for (const track of tracks) {
    const media = one(boxes(track.data, track.end), 'mdia');
    const contents = boxes(media.data, media.end);
    const handler = one(contents, 'hdlr');
    check(handler.data + 12 <= handler.end, 'truncated media handler');
    if (type(handler.data + 8) !== 'vide') continue;
    check(!video, 'multiple video tracks');
    video = {track, media, info: one(contents, 'minf')};
  }
  check(video, 'no video track');
  const sampleTable = one(boxes(video.info.data, video.info.end), 'stbl');
  const children = boxes(sampleTable.data, sampleTable.end);
  if (children.some(entry => entry.type === 'stss')) return blob;

  // Light Writer writes media first, metadata last. Growing the trailing
  // metadata leaves every sample offset and the compressed video untouched.
  check(!top.some(box => box.type === 'moof'
    || (box.start >= movie.end && box.type !== 'free' && box.type !== 'skip')),
    'expected Light Writer’s non-fragmented, trailing MP4 metadata');
  const mediaData = top.filter(box => box.type === 'mdat' && box.end <= movie.start);
  check(mediaData.length > 0, 'missing frame data');
  const description = one(children, 'stsd');
  check(description.data + 8 <= description.end
    && data.getUint32(description.data + 4) === 1, 'expected one AVC sample description');
  const avc = one(boxes(description.data + 8, description.end), 'avc1');
  check(avc.data + 78 <= avc.end, 'truncated AVC sample description');
  const config = one(boxes(avc.data + 78, avc.end), 'avcC');
  check(config.data + 5 <= config.end, 'truncated AVC configuration');
  const lengthSize = (data.getUint8(config.data + 4) & 3) + 1;

  const sizes = one(children, 'stsz');
  check(sizes.data + 12 <= sizes.end, 'truncated sample-size table');
  const fixedSize = data.getUint32(sizes.data + 4);
  const sampleCount = data.getUint32(sizes.data + 8);
  check(sampleCount > 0 && sizes.end === sizes.data + 12 + (fixedSize ? 0 : 4 * sampleCount),
    'invalid sample-size table');
  const offsets = children.filter(entry => entry.type === 'stco' || entry.type === 'co64');
  check(offsets.length === 1, 'expected one chunk-offset table');
  const stride = offsets[0].type === 'co64' ? 8 : 4;
  const chunks = table(offsets[0], stride);
  const mapping = table(one(children, 'stsc'), 12);
  check(chunks.count > 0 && mapping.count > 0, 'empty chunk table');
  const samplesForChunk = [];
  for (let i = 0; i < mapping.count; i++) {
    const at = mapping.start + i * 12;
    const first = data.getUint32(at);
    const count = data.getUint32(at + 4);
    check(first <= chunks.count && count > 0 && data.getUint32(at + 8) === 1
      && (i === 0 ? first === 1 : first > samplesForChunk[i - 1].first),
      'invalid sample-to-chunk table');
    samplesForChunk.push({first, count});
  }

  const keyframes = [];
  let sample = 0;
  let group = 0;
  for (let chunk = 1; chunk <= chunks.count; chunk++) {
    if (samplesForChunk[group + 1]?.first === chunk) group++;
    const at = chunks.start + (chunk - 1) * stride;
    let start = stride === 8 ? Number(data.getBigUint64(at)) : data.getUint32(at);
    const payload = mediaData.find(box => start >= box.data && start < box.end);
    check(payload, 'chunk points outside the frame data');
    for (let i = 0; i < samplesForChunk[group].count; i++) {
      check(sample < sampleCount, 'chunk table contains too many frames');
      const size = fixedSize || data.getUint32(sizes.data + 12 + sample * 4);
      const end = start + size;
      check(size > 0 && end <= payload.end, 'frame points outside the frame data');
      let idr = false;
      for (let pos = start; pos < end;) {
        check(pos + lengthSize < end, 'truncated AVC frame');
        let length = 0;
        for (let b = 0; b < lengthSize; b++) length = length * 256 + data.getUint8(pos++);
        check(length > 0 && length <= end - pos, 'invalid AVC unit length');
        if ((data.getUint8(pos) & 31) === 5) idr = true;
        pos += length;
      }
      sample++;
      if (idr) keyframes.push(sample);
      start = end;
    }
  }
  check(sample === sampleCount && keyframes[0] === 1, 'incomplete frame or keyframe index');
  if (keyframes.length === sampleCount) return blob;

  const syncTable = new Uint8Array(16 + keyframes.length * 4);
  const sync = new DataView(syncTable.buffer);
  sync.setUint32(0, syncTable.length);
  sync.setUint32(4, 0x73747373); // stss
  sync.setUint32(12, keyframes.length);
  keyframes.forEach((frame, i) => sync.setUint32(16 + i * 4, frame));
  const metadata = new Uint8Array(data.buffer.slice(movie.start, movie.end));
  const view = new DataView(metadata.buffer);
  for (const box of [movie, video.track, video.media, video.info, sampleTable]) {
    const size = box.end - box.start + syncTable.length;
    check(box.standardSize && size <= 0xffffffff, 'unsupported growing box size');
    view.setUint32(box.start - movie.start, size);
  }
  const insertAt = sampleTable.end - movie.start;
  return new Blob([blob.slice(0, movie.start), metadata.subarray(0, insertAt),
    syncTable, metadata.subarray(insertAt), blob.slice(movie.end)], {type: 'video/mp4'});
}
