"""Measure adjacent-frame motion at user-selected static landmarks."""
import argparse, json, subprocess
from pathlib import Path
import cv2 as cv
import numpy as np
from tripod import read, measure, detail

def frames(path,w,h):
    cmd = ['ffmpeg','-v','error','-i',path,'-pix_fmt','gray','-f','rawvideo','-']
    with subprocess.Popen(cmd,stdout=subprocess.PIPE) as proc:
        while True:
            buf = proc.stdout.read(w*h)
            if not buf:
                break
            yield np.frombuffer(buf,'u1').reshape(h,w)
        if proc.wait():
            raise RuntimeError(path)

def track(images,w,h,xy,scale,count):
    points = np.rint(xy*[w,h]).astype(int)
    if len(points)<4 or np.any(points<80) or np.any(points>=[w-80,h-80]):
        raise ValueError('Choose at least four landmarks, 80 pixels clear of borders')
    prev = None
    values = []
    for img in images:
        if prev:
            obs = measure(img,prev)
            if len(obs)<max(4,len(points)*.6):
                raise ValueError(f'Insufficient tracks at pair {len(values)}')
            values.append(float(np.median(np.linalg.norm(obs[:,2:4],axis=1))*scale))
        prev = [(x,y,detail(img[y-56:y+56,x-56:x+56])[8:-8,8:-8]) for x,y in points]
    if len(values)!=count-1:
        raise ValueError('Frame count mismatch')
    return dict(rms=float(np.sqrt(np.mean(np.square(values)))),p95=float(np.percentile(values,95)),
                peak=max(values),per_pair=values)

if __name__=='__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--plan',required=True)
    ap.add_argument('--points',required=True,help='JSON array of normalized [x,y] pairs')
    ap.add_argument('--videos',nargs='+',required=True)
    ap.add_argument('--output',required=True)
    args = ap.parse_args()
    cv.setNumThreads(1)
    p = np.load(args.plan,allow_pickle=False)
    xy = np.asarray(json.loads(args.points),float)
    W,H = int(p['W']),int(p['H'])
    count = len(p['files'])
    stats = {'source':track(map(read,p['files']),W,H,xy,1,count)}
    for path in args.videos:
        probe = subprocess.check_output(['ffprobe','-v','error','-select_streams','v:0',
            '-show_entries','stream=width,height','-of','csv=p=0',path],text=True)
        w,h = map(int,probe.strip().split(','))
        if abs(h*W/w-H)>2:
            raise ValueError('Use uncropped matching-aspect outputs')
        stats[path] = track(frames(path,w,h),w,h,xy,W/w,count)
    Path(args.output).write_text(json.dumps(stats,indent=2))
