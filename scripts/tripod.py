"""Fixed-reference registration for small tripod movement on static scenery."""
import cv2 as cv
import numpy as np
import json, time
from concurrent.futures import ThreadPoolExecutor

def read(path):
    img = cv.imread(str(path), cv.IMREAD_GRAYSCALE)
    if img is None:
        raise ValueError(path)
    return img

def detail(img):
    a = img.astype('f')
    return cv.GaussianBlur(a,(5,5),1) - cv.GaussianBlur(a,(19,19),3)

def anchors(ref, band):
    h,w = ref.shape
    y0,y1 = [int(v*h) for v in band]
    if not 0 <= y0 < y1 <= h or y1-y0 < 128 or w < 768:
        raise ValueError("Choose a wider static band or larger source")
    points = []
    for i in range(12):
        x0,x1 = i*w//12,(i+1)*w//12
        a = ref[y0:y1,x0:x1]
        score = cv.cornerMinEigenVal(a,5)
        for y in (0, len(a)//2):
            b = score[y:y+len(a)//2]
            _,_,_,(u,v) = cv.minMaxLoc(b)
            x = int(np.clip(x0+u,80,w-81))
            z = int(np.clip(y0+y+v,80,h-81))
            points.append((x,z,detail(ref[z-56:z+56,x-56:x+56])[8:-8,8:-8]))
    return points

def measure(img, points):
    result = []
    for x,y,t in points:
        a = detail(img[y-80:y+80,x-80:x+80])[8:-8,8:-8]
        c = cv.matchTemplate(a,t,cv.TM_CCOEFF_NORMED)
        _,score,_,(u,v) = cv.minMaxLoc(c)
        if score < .40 or min(u,v,48-u,48-v)<1:
            continue
        # Fit a 2D quadratic to the correlation peak, including the cross term.
        p,q,r,s,m,f,g,j,k = c[v-1:v+2,u-1:u+2].ravel().astype(float)
        cross = (k-g-r+p)/4
        H = np.array([[2*m-s-f,-cross],[-cross,2*m-q-j]])
        if np.linalg.det(H) < 1e-7:
            continue
        dx,dy = np.linalg.solve(H,[(f-s)/2,(j-q)/2])
        if max(abs(dx),abs(dy))<1:
            result.append((x,y,u-24+dx,v-24+dy,score))
    return np.array(result).reshape(-1,5)

def scan(files, band, output):
    start = time.monotonic()
    cv.setNumThreads(1)
    ref = read(files[len(files)//2])
    h,w = ref.shape
    pts = anchors(ref, band)
    def worker(path):
        im = read(path)
        if im.shape != ref.shape:
            raise ValueError(f"Inconsistent size: {path}")
        return measure(im,pts)
    with ThreadPoolExecutor(4) as pool:
        matches = [a.tolist() for a in pool.map(worker, files)]
    data = dict(matches=matches, band=band, width=w, height=h, seconds=time.monotonic()-start)
    with open(output,'w') as stream:
        json.dump(data,stream)
    return data

def solve(data,n=5):
    w,h = data['width'],data['height']
    params,counts = [],[]
    for i,m in enumerate(data['matches']):
        a = np.asarray(m,float).reshape(-1,5)
        if len(a)<8:
            raise ValueError(f"Frame {i}: insufficient features")
        p,e = robust(a,w,h,n)
        good = e < 1
        if good.sum()<max(8,len(a)*.6) or np.ptp(a[good,0])<w*.6:
            raise ValueError(f"Frame {i}: insufficient static consensus; check band")
        params.append(p)
        counts.append(int(good.sum()))
    p = np.zeros((len(params),5))
    p[:,:n] = params
    x,y = (w-1)/2,(h-1)/2
    T = np.array([[1,0,x],[0,1,y],[0,0,1.]])
    U = np.linalg.inv(T)
    def pose(row):
        dx,dy,s,r,k = row
        s,r,k = 1+s/(w/2),r/(w/2),k/(w/2)**2
        return np.array([[s,-r,dx],[r,s,dy],[-k,0,1.]])
    M = np.array([pose(row) for row in p]) @ np.linalg.inv(pose(np.median(p,axis=0)))
    corners = np.array([[u,v,1] for u in (-x,x) for v in (-y,y)]).T
    for zoom in np.arange(1,1.02001,.0001):
        A = M @ np.diag([1/zoom,1/zoom,1])
        q = A @ corners
        if np.all(q[:,2]>.95) and np.all(abs(q[:,:2]/q[:,2:]) <= np.array([x-2,y-2])[:,None]):
            break
    else:
        raise ValueError("Required zoom exceeds 2%; inspect motion")
    return T@A@U,dict(min_inliers=min(counts),zoom=float(zoom),range_px=np.ptp(p[:,:2],axis=0).tolist(),
        roll_range_deg=float(np.ptp(np.arctan2(p[:,3],w/2+p[:,2]))*180/np.pi),
        parameters=n,analysis_seconds=data['seconds'],band=data['band'])

def model(a,w,h,n):
    # Centered coordinates in half-width units. One horizontal perspective term.
    x,y = ((a[:,:2]-[(w-1)/2,(h-1)/2])/(w/2)).T
    one,zero = np.ones_like(x),np.zeros_like(x)
    return np.stack(([one,zero,x,-y,x*x],[zero,one,y,x,x*y]),axis=2).transpose(1,2,0)[:,:,:n]

def robust(a,w,h,n):
    A = model(a,w,h,n)
    mask = np.ones(len(a),bool)
    for _ in range(4):
        p = np.linalg.lstsq(A[mask].reshape(-1,n),a[mask,2:4].ravel(),rcond=None)[0]
        err = np.linalg.norm(A@p-a[:,2:4],axis=1)
        mask = err < max(.55,2.5*np.median(err))
    return p,err

def choose(data):
    """Prefer the simplest fit unless held-out points improve materially."""
    errors = {n:[] for n in (2,4,5)}
    w,h = data['width'],data['height']
    for m in data['matches']:
        a = np.asarray(m,float).reshape(-1,5)
        if len(a)<8:
            raise ValueError('Insufficient static features for cross-validation')
        for j in range(3):
            test = np.arange(len(a))%3 == j
            for n in errors:
                p,_ = robust(a[~test],w,h,n)
                residual = model(a[test],w,h,n)@p-a[test,2:4]
                errors[n].extend(np.linalg.norm(residual,axis=1))
    scores = {n:float(np.percentile(v,95)) for n,v in errors.items()}
    best = 2
    for n in (4,5):
        if scores[n] < min(.80*scores[best],scores[best]-.08):
            best = n
    return best,scores
